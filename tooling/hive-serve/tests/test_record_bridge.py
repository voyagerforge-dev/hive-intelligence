"""Tests for the Pillar 1 card-to-record bridge (`get_card` notice + MCP `get_record` contract)."""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import anyio
import yaml
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

from hiveserve import record_bridge, tools
from hiveserve.config import Settings
from hiveserve.mcp_app import build_mcp

FIXTURES = Path(__file__).parent / "fixtures" / "records"
SHARED_FIXTURES, CLIENTS_FIXTURES = FIXTURES / "shared", FIXTURES / "clients"


def _write_doc_record(
    root: Path,
    namespace: str,
    name: str,
    version: str,
    *,
    sections: list[tuple[str, str]] = (("overview", "Overview"), ("config", "Configuration")),
    tables: int = 1,
    body: str = "## 1 Overview {#overview}\n\nCall /api/v1/params/save with ERR::1010.\n",
    frontmatter: dict | None = None,
    precomputed_anchors: list[str] | None = None,
    precomputed_text_bytes: int | None = None,
    rows: list[dict] | None = None,
) -> str:
    rec_id = f"{namespace}/doc/{name}"
    cite = f"{rec_id}@{version}"
    rec_dir = root / "documents" / name / version
    rec_dir.mkdir(parents=True, exist_ok=True)
    header: dict = {
        "type": "document-record",
        "id": rec_id,
        "version": version,
        "cite": cite,
        "source": {"files": [f"{name}.md"]},
        "sections": [
            {"id": sid, "cite": f"{cite}#{sid}", "number": str(i + 1),
             "title": title, "level": 1, "parent": None}
            for i, (sid, title) in enumerate(sections)
        ],
        "tables": [
            {"id": f"t{i + 1}", "cite": f"{cite}#t{i + 1}", "section": sections[0][0],
             "rows": 2, "columns": ["Key", "Value"], "caption": None}
            for i in range(tables)
        ],
        "figures": [],
    }
    if precomputed_text_bytes is not None:
        header["text_bytes"] = precomputed_text_bytes
    if precomputed_anchors is not None:
        header["anchors"] = precomputed_anchors
    (rec_dir / "record.yaml").write_text(
        yaml.safe_dump(header, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    fm = frontmatter or {"type": "document", "id": rec_id, "version": version}
    (rec_dir / "text.md").write_text(
        f"---\n{yaml.safe_dump(fm, sort_keys=False, allow_unicode=True)}---\n\n{body}",
        encoding="utf-8",
    )
    rows_lines = "".join(json.dumps(r) + "\n" for r in (rows or []))
    (rec_dir / "rows.jsonl").write_text(rows_lines, encoding="utf-8")
    (rec_dir / "ledger.jsonl").write_text("", encoding="utf-8")
    return cite


def _write_card(path: Path, title: str, sources: list, body: str = "Card body.\n") -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    fm = yaml.safe_dump({"title": title, "sources": sources}, sort_keys=False)
    content = f"---\n{fm}---\n\n{body}"
    path.write_text(content, encoding="utf-8")
    return content


def _hiveserve() -> str:
    exe = shutil.which("hiveserve", path=str(Path(sys.executable).parent))
    assert exe, "hiveserve console script is not installed in this environment"
    return exe


def _over_stdio(tmp_path: Path, env: dict[str, str], session_fn):
    params = StdioServerParameters(
        command=_hiveserve(), args=["serve", "--stdio"], env=env, cwd=str(tmp_path)
    )

    async def run():
        with anyio.fail_after(60):
            async with stdio_client(params) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                return await session_fn(session)

    return anyio.run(run)


# --------------------------------------------------------------------------
# Activation gate & byte-for-byte invariance when disabled
# --------------------------------------------------------------------------

def test_get_card_is_byte_for_byte_unchanged_when_records_disabled_or_uncited(tmp_path):
    concepts = tmp_path / "concepts"
    shared = tmp_path / "records"
    cite = _write_doc_record(shared / "widget", "widget", "spec", "v1")

    cited_raw = _write_card(concepts / "widget/cited.md", "Cited", [cite])
    uncited_raw = _write_card(concepts / "widget/uncited.md", "Uncited", ["https://example.invalid"])

    # Disabled (records_dir=None or "") -> byte-for-byte unchanged.
    assert tools.get_card_text(concepts, "widget/cited") == cited_raw
    assert tools.get_card_text(concepts, "widget/cited", records_dir="") == cited_raw
    # Enabled, but card cites no resolvable source records -> byte-for-byte unchanged.
    assert tools.get_card_text(concepts, "widget/uncited", records_dir=shared) == uncited_raw


# --------------------------------------------------------------------------
# Strict cross-client isolation invariant
# --------------------------------------------------------------------------

def test_strict_cross_client_isolation_for_source_record_notices(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    shared = tmp_path / "records"

    shared_cite = _write_doc_record(
        shared / "widget", "widget", "handbook", "v1",
        precomputed_anchors=["SHARED_TOKEN_ONE"], precomputed_text_bytes=2048,
    )
    alpha_cite = _write_doc_record(
        clients / "alpha", "alpha", "secret-alpha", "v1",
        precomputed_anchors=["ALPHA_SECRET_KEY"], precomputed_text_bytes=3072,
    )
    beta_cite = _write_doc_record(
        clients / "beta", "beta", "secret-beta", "v1",
        precomputed_anchors=["BETA_SECRET_KEY"], precomputed_text_bytes=4096,
    )

    # Shared card citing shared + alpha + beta + missing: MUST advertise ONLY shared.
    _write_card(
        concepts / "widget/shared-card.md", "Shared",
        [shared_cite, alpha_cite, beta_cite, "widget/doc/missing@v1"],
    )
    shared_out = tools.get_card_text(
        concepts, "widget/shared-card", clients_dir=clients, records_dir=shared
    )
    assert "Available source records" in shared_out
    shared_notice = shared_out.split("Available source records", 1)[1]
    assert shared_cite in shared_notice and "SHARED_TOKEN_ONE" in shared_notice
    assert alpha_cite not in shared_notice and "ALPHA_SECRET_KEY" not in shared_out
    assert beta_cite not in shared_notice and "BETA_SECRET_KEY" not in shared_out
    assert "missing" not in shared_notice

    # Shared card citing ONLY a client record -> fail-closed, byte-for-byte unchanged.
    client_only_raw = _write_card(
        concepts / "widget/leak-attempt.md", "Leak Attempt", [alpha_cite]
    )
    assert tools.get_card_text(
        concepts, "widget/leak-attempt", clients_dir=clients, records_dir=shared
    ) == client_only_raw

    # Client alpha card citing shared + alpha + beta -> advertises shared + alpha, NEVER beta.
    _write_card(
        clients / "alpha/memory/alpha-card.md", "Alpha Card",
        [shared_cite, alpha_cite, beta_cite],
    )
    alpha_out = tools.get_card_text(
        concepts, "clients/alpha/memory/alpha-card", clients_dir=clients, records_dir=shared
    )
    alpha_notice = alpha_out.split("Available source records", 1)[1]
    assert shared_cite in alpha_notice
    assert alpha_cite in alpha_notice and "ALPHA_SECRET_KEY" in alpha_notice
    assert beta_cite not in alpha_notice and "BETA_SECRET_KEY" not in alpha_out
    alpha_lines = {line.split(" (")[0]: line for line in alpha_notice.splitlines()}
    assert f"- {alpha_cite} [client=alpha]" in alpha_lines
    assert f"- {shared_cite}" in alpha_lines and "[client=" not in alpha_lines[f"- {shared_cite}"]
    assert "[client=" not in shared_notice

    # Client card works even when shared RECORDS_DIR is empty (client records in CLIENTS_DIR).
    alpha_no_shared = tools.get_card_text(
        concepts, "clients/alpha/memory/alpha-card", clients_dir=clients, records_dir=""
    )
    alpha_no_shared_notice = alpha_no_shared.split("Available source records", 1)[1]
    assert alpha_cite in alpha_no_shared_notice
    assert shared_cite not in alpha_no_shared_notice
    assert beta_cite not in alpha_no_shared_notice


# --------------------------------------------------------------------------
# Precomputed metadata vs fallback + YAML-frontmatter bug guard
# --------------------------------------------------------------------------

def test_precomputed_record_yaml_metadata_avoids_reparsing_text_md(tmp_path):
    concepts = tmp_path / "concepts"
    shared = tmp_path / "records"
    cite = _write_doc_record(
        shared / "widget", "widget", "precomputed", "v1",
        sections=[("s1", "Overview"), ("s2", "Config"), ("s3", "Errors"), ("s4", "Appendix")],
        tables=2,
        precomputed_text_bytes=4096,
        precomputed_anchors=["/api/v1/params/save", "ERR::1010", "service.param.depth", "A4", "A5"],
    )
    # Remove text.md to prove precomputed record.yaml metadata is used without touching text.md.
    (shared / "widget/documents/precomputed/v1/text.md").unlink()

    _write_card(concepts / "widget/card.md", "Precomputed", [{"kind": "record", "ref": f"{cite}#s1"}])
    out = tools.get_card_text(concepts, "widget/card", records_dir=shared)
    assert f"- {cite} (4.0 KB, 2 tbls)" in out
    assert "sections: Overview; Config; Errors (+1 more)" in out
    assert "anchors: /api/v1/params/save, ERR::1010, service.param.depth, A4" in out
    assert "A5" not in out  # Capped at 4 anchors per record in the notice.


def test_notice_reflects_a_record_changed_on_disk(tmp_path):
    concepts, shared = tmp_path / "concepts", tmp_path / "records"
    cite = _write_doc_record(
        shared / "widget", "widget", "cached", "v1",
        precomputed_text_bytes=2048, precomputed_anchors=["FIRST_ANCHOR"],
    )
    _write_card(concepts / "widget/card.md", "Cached", [cite])
    first = tools.get_card_text(concepts, "widget/card", records_dir=shared)
    assert "2.0 KB" in first and "FIRST_ANCHOR" in first

    _write_doc_record(
        shared / "widget", "widget", "cached", "v1",
        precomputed_text_bytes=5120, precomputed_anchors=["SECOND_ANCHOR"],
    )
    changed = tools.get_card_text(concepts, "widget/card", records_dir=shared)
    assert "5.0 KB" in changed and "SECOND_ANCHOR" in changed and "FIRST_ANCHOR" not in changed


def test_fallback_strips_yaml_frontmatter_markdown_anchors_and_figure_ocr(tmp_path):
    concepts = tmp_path / "concepts"
    shared = tmp_path / "records"
    body = (
        "## 1 Setup {#setup-heading-id}\n\n"
        "Use `/api/v1/jobs/run` and `service.param.depth` with code `ERR::2040`.\n\n"
        "[[figure fig01]]\n"
        "Caption: Architecture\n"
        "Text in the picture: OCR_NOISE_999; /ocr/only/endpoint\n"
    )
    cite = _write_doc_record(
        shared / "widget", "widget", "legacy", "v1",
        sections=[("setup-heading-id", "Setup")],
        tables=0,
        body=body,
        frontmatter={
            "type": "document",
            "id": "widget/doc/legacy",
            "version": "v1",
            "converter": {
                "via": "reader-service",
                "endpoint": "/v1/read/file",
                "api_version": "v1",
                "model": "SyntheticReaderModel",
            },
        },
        # Deliberately omit precomputed anchors & text_bytes to force fallback.
    )
    _write_card(concepts / "widget/legacy.md", "Legacy", [cite])
    out = tools.get_card_text(concepts, "widget/legacy", records_dir=shared)
    assert f"- {cite} (" in out
    assert "tbl" not in out  # table count omitted when 0
    assert "/api/v1/jobs/run" in out
    assert "service.param.depth" in out
    assert "ERR::2040" in out
    # Frontmatter metadata, markdown anchors, and raw figure OCR noise must never leak.
    for leaked in (
        "/v1/read/file", "api_version", "SyntheticReaderModel",
        "setup-heading-id", "OCR_NOISE_999", "/ocr/only/endpoint",
    ):
        assert leaked not in out


# --------------------------------------------------------------------------
# Hard cap: 12 records & 2,500 bytes + overflow line
# --------------------------------------------------------------------------

def test_notice_enforces_12_record_and_2500_byte_hard_caps_with_overflow_line(tmp_path):
    concepts = tmp_path / "concepts"
    shared = tmp_path / "records"
    cites = []
    for i in range(18):
        cites.append(_write_doc_record(
            shared / "widget", "widget", f"dense-specification-document-{i:02d}", "v1",
            sections=[
                ("sec1", f"Architecture Overview Part {i}"),
                ("sec2", f"Configuration Parameters Matrix {i}"),
                ("sec3", f"Error Handling And Recovery {i}"),
                ("sec4", "Extra Section"),
            ],
            tables=2,
            precomputed_text_bytes=5120 + i * 100,
            precomputed_anchors=[
                f"/api/v1/resource/item-{i:02d}/save",
                f"ERR::{1000 + i}",
                f"service.module.param.depth{i:02d}",
                f"QUEUE_WORKER_EVENT_{i:02d}",
            ],
        ))
    _write_card(concepts / "widget/mega.md", "Mega Card", cites)
    full = tools.get_card_text(concepts, "widget/mega", records_dir=shared)
    notice = full.split("Available source records", 1)[1]
    notice_full = "Available source records" + notice.rstrip("\n")
    assert len(notice_full.encode("utf-8")) <= 2500
    record_lines = [
        ln for ln in notice_full.splitlines()
        if ln.startswith("- widget/doc/")
    ]
    assert 1 <= len(record_lines) <= 12
    assert "... and " in notice_full
    assert "find_records" in notice_full and "get_record" in notice_full

    # A tighter byte budget is strictly respected by the formatter.
    summaries = record_bridge.available_card_records(
        shared, None, {"sources": cites}
    )
    tight_notice = record_bridge.format_available_records_notice(summaries, max_bytes=450)
    assert 0 < len(tight_notice.encode("utf-8")) <= 450
    assert "... and " in tight_notice


def test_notice_caps_at_12_even_when_all_records_are_short():
    summaries = [
        record_bridge.RecordSummary(
            cite=f"w/doc/r{i}@v1",
            kind="doc",
            text_bytes=512,
            table_count=0,
            section_titles=("Intro",),
            section_count=1,
            anchors=(),
        )
        for i in range(15)
    ]
    notice = record_bridge.format_available_records_notice(summaries, max_bytes=2500)
    assert len(notice.encode("utf-8")) <= 2500
    rec_lines = [ln for ln in notice.splitlines() if ln.startswith("- w/doc/")]
    assert len(rec_lines) == 12
    assert "- ... and 3 more cited records" in notice


def _summaries(count):
    return [
        record_bridge.RecordSummary(
            cite=f"w/doc/r{i}@v1", kind="doc", text_bytes=512, table_count=0,
            section_titles=("Intro",), section_count=1, anchors=(),
        )
        for i in range(count)
    ]


def test_the_search_hint_of_a_client_card_names_its_client_and_a_shared_card_does_not():
    client_notice = record_bridge.format_available_records_notice(
        _summaries(15), max_bytes=2500, card_id="clients/alpha/memory/x")
    assert '(query, card_id="clients/alpha/memory/x", client="alpha")' in client_notice
    assert "card_id and client" in client_notice.splitlines()[0]

    shared_notice = record_bridge.format_available_records_notice(
        _summaries(15), max_bytes=2500, card_id="core/x")
    assert '(query, card_id="core/x")' in shared_notice
    assert "client" not in shared_notice


# --------------------------------------------------------------------------
# MCP contract tests (in-process MCPServer + real stdio server)
# --------------------------------------------------------------------------

def test_mcp_tool_descriptions_and_wiring_for_bridge_and_get_record(tmp_path):
    concepts = tmp_path / "concepts"
    shared = tmp_path / "records"
    shutil.copytree(SHARED_FIXTURES, shared)
    _write_card(concepts / "widget/hb.md", "Handbook", ["widget/doc/handbook@v1"])

    mcp = build_mcp(
        Settings(
            _env_file=None,
            tool_profile="retrieval",
            concepts_dir=str(concepts),
            clients_dir=str(CLIENTS_FIXTURES),
            records_dir=str(shared),
        ),
        None,
    )

    tools_by_name = {t.name: t for t in anyio.run(mcp.list_tools)}
    assert "Available source records" in (tools_by_name["get_card"].description or "")
    gr_desc = tools_by_name["get_record"].description or ""
    assert "mode" in gr_desc and "sections" in gr_desc and "table_format" in gr_desc
    gr_props = tools_by_name["get_record"].input_schema["properties"]
    assert {"record_id", "client", "offset", "mode", "sections", "table_format"} <= set(gr_props)

    # get_card over MCP includes Available source records notice.
    card_structured = anyio.run(lambda: mcp.call_tool("get_card", {"card_id": "widget/hb"})).structured_content
    assert "Available source records" in card_structured["result"]
    assert "widget/doc/handbook@v1" in card_structured["result"]

    # get_record over MCP: auto-inlines small doc, supports sections=[...] and table_format.
    def call_json(name: str, args: dict) -> dict:
        res = anyio.run(lambda: mcp.call_tool(name, args))
        if res.structured_content is not None:
            return res.structured_content
        return json.loads(res.content[0].text)

    whole = call_json("get_record", {"record_id": "alpha/doc/widget-design@v1.10", "client": "alpha"})
    assert whole["inline_full"] is True and "WID_SPROCKET_QUEUE" in whole["text"]

    multi = call_json("get_record", {
        "record_id": "alpha/doc/widget-design@v1.10",
        "client": "alpha",
        "sections": ["purpose", "t1"],
    })
    assert multi["sections_returned"] == ["purpose", "t1"]
    assert "| Part | Queue name | Handler |" in multi["text"]

    tbl_json = call_json("get_record", {
        "record_id": "alpha/doc/widget-design@v1.10#t1",
        "client": "alpha",
        "table_format": "json",
    })
    assert tbl_json["table_format"] == "json" and len(tbl_json["rows"]) == 4


def test_stdio_mcp_end_to_end_card_bridge_and_get_record(tmp_path):
    concepts = tmp_path / "concepts"
    shared = tmp_path / "records"
    shutil.copytree(SHARED_FIXTURES, shared)
    _write_card(
        concepts / "widget/guide.md", "Guide",
        ["widget/doc/handbook@v1", "alpha/doc/widget-design@v1.10"],
    )
    env = {
        **get_default_environment(),
        "TOOL_PROFILE": "retrieval",
        "CONCEPTS_DIR": str(concepts),
        "CLIENTS_DIR": str(CLIENTS_FIXTURES),
        "RECORDS_DIR": str(shared),
    }

    async def session_fn(s):
        card_res = await s.call_tool("get_card", {"card_id": "widget/guide"})
        card_text = card_res.content[0].text
        rec_res = await s.call_tool("get_record", {"record_id": "widget/doc/handbook@v1"})
        rec_payload = json.loads(rec_res.content[0].text)
        return card_text, rec_payload

    card_text, rec_payload = _over_stdio(tmp_path, env, session_fn)
    assert "Available source records" in card_text
    notice = card_text.split("Available source records", 1)[1]
    assert "widget/doc/handbook@v1" in notice
    assert "alpha/doc/widget-design@v1.10" not in notice  # strict client isolation
    assert rec_payload["found"] is True and rec_payload["inline_full"] is True
    assert "text" in rec_payload and "sections" in rec_payload


def test_source_records_notice_coexists_cleanly_with_visual_assets_notice(tmp_path):
    concepts = tmp_path / "concepts"
    shared = tmp_path / "records"
    assets_dir = tmp_path / "assets"
    (assets_dir / "shared").mkdir(parents=True)
    # Minimal valid GIF89a image.
    (assets_dir / "shared" / "diagram.gif").write_bytes(
        b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x01\x00\x00\x00\x00"
        b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;"
    )
    cite = _write_doc_record(shared / "widget", "widget", "spec", "v1", precomputed_text_bytes=1024,
                             precomputed_anchors=["ERR::1010"])
    (concepts / "widget").mkdir(parents=True)
    (concepts / "widget" / "both.md").write_text(
        f"---\ntitle: Both\nassets:\n  - shared/diagram.gif\nsources:\n  - {cite}\n---\n\nBody.\n",
        encoding="utf-8",
    )
    out = tools.get_card_text(
        concepts, "widget/both", assets_dir=assets_dir, records_dir=shared
    )
    assert "Available visual assets" in out
    assert "shared/diagram.gif" in out
    assert "Available source records" in out
    assert cite in out and "ERR::1010" in out
