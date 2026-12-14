"""Tests for Pillar 3 deterministic retrieval precision and exact-identifier recall.

Covers:
1. Concept-card BM25F + Exact-ID retrieval (`find_concepts`) including cited-record
   propagation and strict client isolation (`client_of_id`).
2. Card-scoped `find_records(query, card_id=...)` with strict cross-client refusal and
   versionless record matching.
3. Full structured table key-value row indexing past 200 characters while keeping wire
   previews bounded, plus the exact-identifier boost over prose.
4. TTL-debounced `_signature()` stat checks.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import anyio
import pytest
import yaml
from hivegen.records import RecordError

from hiveserve import records, tools
from hiveserve.config import Settings
from hiveserve.mcp_app import build_mcp
from hiveserve.resolver import _INDEX_CACHE
from tests.test_semantic import FakeSystemOne, _layer, relevance


@pytest.fixture(autouse=True)
def _clean_caches():
    _INDEX_CACHE.clear()
    records.clear_cache()
    yield
    _INDEX_CACHE.clear()
    records.clear_cache()


def _write_doc_record(
    root: Path,
    namespace: str,
    name: str,
    version: str,
    *,
    sections: list[tuple[str, str, str]] = (
        ("overview", "Overview", "General specification overview."),
    ),
    table_rows: list[dict] | None = None,
    table_columns: list[str] = ("Parameter", "Value", "Notes"),
) -> str:
    rec_id = f"{namespace}/doc/{name}"
    cite = f"{rec_id}@{version}"
    rec_dir = root / "documents" / name / version
    rec_dir.mkdir(parents=True, exist_ok=True)
    header_sections = [
        {"id": sid, "cite": f"{cite}#{sid}", "number": str(i + 1),
         "title": title, "level": 1, "parent": None}
        for i, (sid, title, _) in enumerate(sections)
    ]
    tables = []
    rows_out = []
    if table_rows:
        tables.append({
            "id": "t1",
            "cite": f"{cite}#t1",
            "section": sections[0][0],
            "rows": len(table_rows),
            "columns": list(table_columns),
            "caption": "Parameters",
        })
        for idx, fields in enumerate(table_rows, start=1):
            rows_out.append({
                "id": f"{cite}#t1.r{idx}",
                "table": "t1",
                "row": idx,
                "section": sections[0][0],
                "fields": fields,
            })
    header = {
        "type": "document-record",
        "id": rec_id,
        "version": version,
        "cite": cite,
        "source": {"files": [f"{name}.md"]},
        "sections": header_sections,
        "tables": tables,
        "figures": [],
    }
    (rec_dir / "record.yaml").write_text(
        yaml.safe_dump(header, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    body_blocks = [
        f"## {i + 1} {title} {{#{sid}}}\n\n{text}\n"
        for i, (sid, title, text) in enumerate(sections)
    ]
    fm = {"type": "document", "id": rec_id, "version": version}
    (rec_dir / "text.md").write_text(
        f"---\n{yaml.safe_dump(fm, sort_keys=False, allow_unicode=True)}---\n\n"
        + "\n".join(body_blocks),
        encoding="utf-8",
    )
    (rec_dir / "rows.jsonl").write_text(
        "".join(json.dumps(r) + "\n" for r in rows_out), encoding="utf-8"
    )
    (rec_dir / "ledger.jsonl").write_text("", encoding="utf-8")
    return cite


def _write_card(
    base: Path,
    rel_id: str,
    *,
    title: str,
    description: str = "Synthetic concept description.",
    body: str = "General concept summary.\n",
    sources: list | None = None,
    **extra,
) -> Path:
    path = base / f"{rel_id}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    fm: dict = {"title": title, "description": description, **extra}
    if sources is not None:
        fm["sources"] = sources
    path.write_text(
        f"---\n{yaml.safe_dump(fm, sort_keys=False, allow_unicode=True)}---\n\n{body}",
        encoding="utf-8",
    )
    return path


# ---------------------------------------------------------------------------
# 1. Concept card BM25F + Exact-ID + cited-record propagation & client isolation
# ---------------------------------------------------------------------------

def test_find_concepts_routes_exact_identifiers_and_colon_tails_to_owning_card(tmp_path):
    concepts = tmp_path / "concepts"
    for i in range(15):
        _write_card(
            concepts,
            f"core/noise-{i:02d}",
            title=f"General Service Guide {i}",
            description="Standard service configuration, scanning, sorting, and export guides.",
            body="General instructions for service parameters, scan operations, and printing.\n",
        )
    _write_card(
        concepts,
        "core/doc-export",
        title="External Print Handling",
        description="External print flow overview.",
        body=(
            "Errors raise ERR::1010 on queue SVC_EXPORT_PRINT via hook "
            "ext:order:doc:OrderDocumentPreProcessor.\n"
        ),
    )
    _write_card(
        concepts,
        "core/buffered-scan",
        title="Buffered Rapid Scan",
        description="Mobile rapid scanning overview.",
        body="Controls service.buffered.scan.depth and /api/v1/params/save.\n",
    )
    _write_card(
        concepts,
        "core/sort-clear",
        title="Outbound Sorting Cleanup",
        description="Clearing outbound sort locations.",
        body="Invokes CLEAROBSORTLOCATION when releasing a container.\n",
    )

    assert tools.find_concepts(concepts, "ERR::1010")[0]["id"] == "core/doc-export"
    assert tools.find_concepts(concepts, "SVC_EXPORT_PRINT")[0]["id"] == "core/doc-export"
    assert tools.find_concepts(concepts, "OrderDocumentPreProcessor")[0]["id"] == "core/doc-export"
    assert tools.find_concepts(concepts, "ext:order:doc:OrderDocumentPreProcessor")[0]["id"] == (
        "core/doc-export"
    )
    assert tools.find_concepts(concepts, "service.buffered.scan.depth")[0]["id"] == (
        "core/buffered-scan"
    )
    assert tools.find_concepts(concepts, "/api/v1/params/save")[0]["id"] == "core/buffered-scan"
    assert tools.find_concepts(concepts, "CLEAROBSORTLOCATION")[0]["id"] == "core/sort-clear"


def test_find_concepts_cited_record_propagation_and_strict_client_isolation(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    shared_records = tmp_path / "records"

    shared_cite = _write_doc_record(
        shared_records / "core",
        "core",
        "buffered-spec",
        "v1",
        sections=[("config", "Configuration", "Calls /api/v1/params/save and handles ERR::1010.")],
        table_rows=[
            {
                "Parameter": "service.buffered.scan.depth",
                "Value": "10",
                "Notes": "Overflow raises ERR::1010 on SVC_EXPORT_PRINT.",
            }
        ],
    )
    _write_doc_record(
        shared_records / "core",
        "core",
        "versionless-spec",
        "v2",
        sections=[("hooks", "Hooks", "Runs hook A:B:C:OrderDocumentPreProcessor.")],
    )
    alpha_cite = _write_doc_record(
        clients / "alpha",
        "alpha",
        "alpha-custom",
        "v1",
        sections=[("custom", "Custom", "Alpha-only queue ALPHA_PRIVATE_QUEUE_99.")],
    )
    beta_cite = _write_doc_record(
        clients / "beta",
        "beta",
        "beta-custom",
        "v1",
        sections=[("custom", "Custom", "Beta-only token BETA_PRIVATE_TOKEN_88.")],
    )

    # Compressed shared concept card: omits exact parameter names from its own prose,
    # citing shared_cite (and improperly citing alpha_cite to verify isolation!).
    _write_card(
        concepts,
        "core/compressed-card",
        title="Buffered Scanning Overview",
        description="High-level summary of buffered scanning.",
        body="Summarizes scanning without repeating low-level parameters.\n",
        sources=[shared_cite, alpha_cite],
    )
    # Shared card using a versionless record reference.
    _write_card(
        concepts,
        "core/versionless-card",
        title="Extension Hooks Overview",
        description="High-level summary of extension hooks.",
        body="Overview of extension hooks.\n",
        sources=["core/doc/versionless-spec"],
    )
    # Distractor cards.
    for i in range(5):
        _write_card(
            concepts,
            f"core/distractor-{i}",
            title=f"Service Scanning Notes {i}",
            description="General notes on service scan depth and params.",
            body="Unrelated scanning prose.\n",
        )
    # Alpha client memory card citing alpha_cite + beta_cite (beta must NEVER propagate!).
    _write_card(
        clients,
        "alpha/memory/alpha-note",
        title="Alpha Custom Printing",
        description="Alpha site custom print integration.",
        body="Custom site note without exact identifier.\n",
        type="memory",
        status="approved",
        sources=[alpha_cite, beta_cite],
    )

    # Without records_dir, find_concepts stays functional and backward-compatible.
    assert tools.find_concepts(concepts, "Buffered Scanning Overview")[0]["id"] == (
        "core/compressed-card"
    )
    assert tools.find_concepts(concepts, "SVC_EXPORT_PRINT") == []

    # With records_dir, exact IDs from cited shared record body & table rows propagate to card!
    for q in ("service.buffered.scan.depth", "ERR::1010", "SVC_EXPORT_PRINT", "/api/v1/params/save"):
        hits = tools.find_concepts(concepts, q, records_dir=shared_records)
        assert hits[0]["id"] == "core/compressed-card", f"failed routing {q!r}"

    # Versionless citation propagates newest version's exact IDs (including colon tail).
    assert tools.find_concepts(
        concepts, "OrderDocumentPreProcessor", records_dir=shared_records
    )[0]["id"] == "core/versionless-card"

    # STRICT CLIENT ISOLATION:
    # 1. Shared card MUST NEVER receive alpha_cite's exact identifier, even with client="alpha"!
    assert tools.find_concepts(
        concepts, "ALPHA_PRIVATE_QUEUE_99", clients_dir=clients, records_dir=shared_records
    ) == []
    alpha_hits = tools.find_concepts(
        concepts,
        "ALPHA_PRIVATE_QUEUE_99",
        clients_dir=clients,
        client="alpha",
        records_dir=shared_records,
    )
    assert [h["id"] for h in alpha_hits] == ["clients/alpha/memory/alpha-note"]

    # 2. Alpha card MUST NEVER receive beta's record identifiers!
    assert tools.find_concepts(
        concepts,
        "BETA_PRIVATE_TOKEN_88",
        clients_dir=clients,
        client="alpha",
        records_dir=shared_records,
    ) == []

    # 3. find_concepts_with_reasons keeps the exact reason schema and reports matched exact IDs.
    explained = tools.find_concepts_with_reasons(
        concepts, "ERR::1010", records_dir=shared_records
    )
    assert explained["hits"][0]["id"] == "core/compressed-card"
    assert set(explained["reasons"]["core/compressed-card"]) == {"matched_words", "client"}
    assert "err::1010" in explained["reasons"]["core/compressed-card"]["matched_words"]


def test_find_concepts_propagated_exact_id_stays_compatible_with_semantic_layer(tmp_path):
    concepts = tmp_path / "concepts"
    shared_records = tmp_path / "records"
    cite = _write_doc_record(
        shared_records / "core",
        "core",
        "error-catalog",
        "v1",
        sections=[("codes", "Codes", "Error ERR::1010 indicates a buffer overflow. Related code BUFFER_OVERFLOW_CODE.")],
    )
    _write_card(
        concepts,
        "core/errors",
        title="Buffer Handling",
        description="Overview of buffer handling.",
        body="Summary only.\n",
        shareable=True,
        sources=[cite],
    )
    transport = FakeSystemOne(relevance(lambda _: 0.9))
    result = tools.find_concepts(
        concepts,
        "ERR::1010",
        semantic=_layer(transport),
        records_dir=shared_records,
    )
    assert result["ranking"] == "jev"
    assert [h["id"] for h in result["hits"]] == ["core/errors"]
    assert transport.calls
    sent = transport.seen_text()
    assert "buffer_overflow_code" not in sent.lower()


# ---------------------------------------------------------------------------
# 2. Card-scoped find_records(query, card_id=...) & strict client isolation
# ---------------------------------------------------------------------------

def test_find_records_card_id_scoping_versionless_and_cross_client_refusal(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    shared_records = tmp_path / "records"

    cited_v1 = _write_doc_record(
        shared_records / "core",
        "core",
        "cited-spec",
        "v1",
        sections=[("s1", "Old", "Old version text.")],
    )
    _write_doc_record(
        shared_records / "core",
        "core",
        "cited-spec",
        "v2",
        sections=[("s1", "Scan Config", "Set service.buffered.scan.depth for rapid scanning.")],
    )
    _write_doc_record(
        shared_records / "core",
        "core",
        "uncited-spec",
        "v1",
        sections=[
            (
                "s1",
                "service.buffered.scan.depth",
                "service.buffered.scan.depth repeated service.buffered.scan.depth everywhere.",
            )
        ],
    )
    alpha_cite = _write_doc_record(
        clients / "alpha",
        "alpha",
        "alpha-spec",
        "v1",
        sections=[("s1", "Alpha Override", "Alpha uses service.buffered.scan.depth = 32.")],
    )
    beta_cite = _write_doc_record(
        clients / "beta",
        "beta",
        "beta-spec",
        "v1",
        sections=[("s1", "Beta Override", "Beta uses service.buffered.scan.depth = 64.")],
    )

    # Shared card citing versioned cited_v1 (resolves to newest v2!) AND improperly listing alpha_cite.
    _write_card(
        concepts,
        "core/scan-card",
        title="Scan Card",
        sources=[cited_v1, alpha_cite],
    )
    # Shared card citing versionless core/doc/cited-spec.
    _write_card(
        concepts,
        "core/scan-versionless",
        title="Scan Versionless",
        sources=["core/doc/cited-spec"],
    )
    # Shared card citing no records.
    _write_card(concepts, "core/no-sources", title="No Sources", sources=[])
    # Alpha client card citing shared cited-spec + alpha_cite + beta_cite.
    _write_card(
        clients,
        "alpha/memory/alpha-scan",
        title="Alpha Scan",
        type="memory",
        status="approved",
        sources=["core/doc/cited-spec", alpha_cite, beta_cite],
    )

    # Global search finds uncited-spec too.
    global_recs = {
        h["record"]
        for h in records.find(shared_records, clients, "service.buffered.scan.depth")
    }
    assert {"core/doc/cited-spec", "core/doc/uncited-spec"} <= global_recs

    # Card-scoped search restricts strictly to cited-spec (newest v2), excluding uncited-spec!
    scoped = records.find(
        shared_records,
        clients,
        "service.buffered.scan.depth",
        card_id="core/scan-card",
        concepts_dir=concepts,
    )
    assert len(scoped) == 1
    assert scoped[0]["id"] == "core/doc/cited-spec@v2#s1"

    # Versionless citation matches newest version identically.
    scoped_vless = records.find(
        shared_records,
        clients,
        "service.buffered.scan.depth",
        card_id="core/scan-versionless",
        concepts_dir=concepts,
    )
    assert [h["id"] for h in scoped_vless] == ["core/doc/cited-spec@v2#s1"]

    # Shared card NEVER leaks alpha's client record even when caller passes client="alpha"!
    shared_with_alpha = records.find(
        shared_records,
        clients,
        "Alpha Override",
        client="alpha",
        card_id="core/scan-card",
        concepts_dir=concepts,
    )
    assert shared_with_alpha == []

    # Client alpha card with client="alpha" sees shared cited-spec AND alpha-spec, NEVER beta-spec!
    alpha_scoped = records.find(
        shared_records,
        clients,
        "service.buffered.scan.depth",
        client="alpha",
        card_id="clients/alpha/memory/alpha-scan",
        concepts_dir=concepts,
    )
    assert {h["record"] for h in alpha_scoped} == {"core/doc/cited-spec", "alpha/doc/alpha-spec"}

    # STRICT CROSS-CLIENT REFUSAL: alpha card with client=None or client="beta" returns []!
    assert records.find(
        shared_records,
        clients,
        "service.buffered.scan.depth",
        client=None,
        card_id="clients/alpha/memory/alpha-scan",
        concepts_dir=concepts,
    ) == []
    assert records.find(
        shared_records,
        clients,
        "service.buffered.scan.depth",
        client="beta",
        card_id="clients/alpha/memory/alpha-scan",
        concepts_dir=concepts,
    ) == []

    # Missing, traversal, or uncited cards fail closed with [].
    for bad_card in ("core/missing", "../outside/secret", "core/no-sources", "   "):
        assert records.find(
            shared_records,
            clients,
            "service.buffered.scan.depth",
            card_id=bad_card,
            concepts_dir=concepts,
        ) == []

    # Unset concepts_dir for a shared card refuses with a message naming CONCEPTS_DIR.
    with pytest.raises(ValueError, match="CONCEPTS_DIR"):
        records.find(
            shared_records, clients, "service.buffered.scan.depth", card_id="core/scan-card"
        )


def test_mcp_find_records_card_id_and_get_card_notice_hint(tmp_path):
    concepts = tmp_path / "concepts"
    shared_records = tmp_path / "records"
    cites = []
    for i in range(15):
        cites.append(
            _write_doc_record(
                shared_records / "core",
                "core",
                f"spec-{i:02d}",
                "v1",
                sections=[("s1", f"Section {i}", f"Contains token SPEC_TOKEN_{i:02d}.")],
            )
        )
    _write_doc_record(
        shared_records / "core",
        "core",
        "uncited",
        "v1",
        sections=[("s1", "Uncited", "Also contains SPEC_TOKEN_03.")],
    )
    _write_card(concepts, "core/mega", title="Mega Card", sources=cites)

    mcp = build_mcp(
        Settings(
            _env_file=None,
            tool_profile="retrieval",
            concepts_dir=str(concepts),
            clients_dir="",
            records_dir=str(shared_records),
        ),
        None,
    )

    tools_by_name = {t.name: t for t in anyio.run(mcp.list_tools)}
    assert "card_id" in tools_by_name["find_records"].inputSchema["properties"]

    # get_card overflow notice names card_id for scoped follow-up search.
    _, card_payload = anyio.run(lambda: mcp.call_tool("get_card", {"card_id": "core/mega"}))
    assert 'card_id="core/mega"' in card_payload["result"]

    # find_records via MCP scopes strictly to core/mega's cited records (excludes uncited).
    _, scoped_payload = anyio.run(
        lambda: mcp.call_tool("find_records", {"query": "SPEC_TOKEN_03", "card_id": "core/mega"})
    )
    scoped_records = [h["record"] for h in scoped_payload["result"]]
    assert scoped_records[0] == "core/doc/spec-03"
    assert "core/doc/uncited" not in scoped_records

    # find_concepts via MCP propagates exact IDs from cited records.
    _, concept_payload = anyio.run(
        lambda: mcp.call_tool("find_concepts", {"query": "SPEC_TOKEN_03"})
    )
    assert concept_payload["result"][0]["id"] == "core/mega"


def test_a_versioned_citation_propagates_and_scopes_to_the_newest_version(tmp_path):
    concepts = tmp_path / "concepts"
    shared_records = tmp_path / "records"
    cited_v1 = _write_doc_record(
        shared_records / "core", "core", "spec", "v1",
        sections=[("s1", "Old", "Version one handles CLEAROBSORTLOCATION only.")],
    )
    _write_doc_record(
        shared_records / "core", "core", "spec", "v2",
        sections=[("s1", "New", "Version two handles RESETSTAGINGAREA only.")],
    )
    _write_card(concepts, "core/spec-card", title="Spec Card", sources=[cited_v1])
    for i in range(3):
        _write_card(concepts, f"core/noise-{i}", title=f"Noise {i}")

    def routed(query):
        return [h["id"] for h in tools.find_concepts(concepts, query, records_dir=shared_records)]

    def scoped(query):
        return [h["id"] for h in records.find(shared_records, "", query,
                                              card_id="core/spec-card", concepts_dir=concepts)]

    assert routed("CLEAROBSORTLOCATION") == [] and scoped("CLEAROBSORTLOCATION") == []
    assert routed("RESETSTAGINGAREA") == ["core/spec-card"]
    assert scoped("RESETSTAGINGAREA") == ["core/doc/spec@v2#s1"]


def test_find_records_still_reaches_a_name_by_a_fragment_of_it(tmp_path):
    shared_records = tmp_path / "records"
    _write_doc_record(
        shared_records / "core", "core", "queues", "v1",
        table_rows=[{"Parameter": "ALLOCATION_QUEUE", "Value": "5", "Notes": "Holds work."}],
    )
    hits = records.find(shared_records, "", "alloc")
    assert [h["id"] for h in hits] == ["core/doc/queues@v1#t1.r1"]


# ---------------------------------------------------------------------------
# 3. Full structured table KV indexing past 200 chars & bounded wire previews
# ---------------------------------------------------------------------------

def test_full_table_row_indexed_past_200_chars_with_bounded_wire_preview(tmp_path):
    shared_records = tmp_path / "records"
    long_prefix = "Detailed operational guidance for queue routing and retry policy. " * 5  # 330 chars
    assert len(long_prefix) > 300
    long_cell = (
        f"{long_prefix}Trigger code ERR::1010 on SVC_EXPORT_PRINT with "
        f"parameter service.buffered.scan.depth."
    )
    _write_doc_record(
        shared_records / "core",
        "core",
        "table-spec",
        "v1",
        sections=[
            (
                "prose",
                "Overview",
                "General overview mentioning service.buffered.scan.depth in passing prose.",
            )
        ],
        table_rows=[
            {
                "Parameter": "service.buffered.scan.depth",
                "Default": "16",
                "Description": long_cell,
            }
        ],
        table_columns=("Parameter", "Default", "Description"),
    )

    # Token located > 330 chars into a table cell MUST be indexed and retrieved.
    hits = records.find(shared_records, "", "ERR::1010")
    assert hits and hits[0]["id"] == "core/doc/table-spec@v1#t1.r1"
    # A second identifier in the same long cell MUST also match.
    hits_second = records.find(shared_records, "", "SVC_EXPORT_PRINT")
    assert hits_second and hits_second[0]["id"] == "core/doc/table-spec@v1#t1.r1"

    # Wire output preview remains bounded (<= 203 chars per cell with "...").
    preview_desc = hits[0]["preview"]["Description"]
    assert len(preview_desc) <= 203
    assert preview_desc.endswith("...")
    assert "ERR::1010" not in preview_desc

    # Structured table KV row outranks raw prose for the shared parameter query.
    kv_hits = records.find(shared_records, "", "service.buffered.scan.depth")
    assert kv_hits[0]["type"] == "row"
    assert kv_hits[0]["id"] == "core/doc/table-spec@v1#t1.r1"


# ---------------------------------------------------------------------------
# 4. TTL-debounced stat() check
# ---------------------------------------------------------------------------

def test_stat_signature_is_debounced_within_ttl_across_many_docs(
    tmp_path, monkeypatch
):
    shared_records = tmp_path / "records"
    num_docs = 250
    for i in range(num_docs):
        _write_doc_record(
            shared_records / "core",
            "core",
            f"synthetic-doc-{i:04d}",
            "v1",
            sections=[
                (
                    "s1",
                    f"Module {i}",
                    f"Specification for module {i} with parameter service.mod{i:04d}.depth.",
                )
            ],
            table_rows=[
                {
                    "Key": f"SVC_QUEUE_{i:04d}",
                    "Endpoint": f"/api/v1/mod{i:04d}/run",
                    "Code": f"ERR::{1000 + i}",
                }
            ],
            table_columns=("Key", "Endpoint", "Code"),
        )

    sig_calls = 0
    real_signature = records._signature

    def counting_signature(roots):
        nonlocal sig_calls
        sig_calls += 1
        return real_signature(roots)

    monkeypatch.setattr(records, "_signature", counting_signature)
    clock = [1000.0]
    monkeypatch.setattr(records.time, "monotonic", lambda: clock[0])

    # Cold call builds index and calls _signature exactly once.
    cold = records.find(shared_records, "", "SVC_QUEUE_0123")
    assert cold and cold[0]["id"] == "core/doc/synthetic-doc-0123@v1#t1.r1"
    assert sig_calls == 1

    # 25 warm calls within TTL MUST NOT re-walk disk (_signature stays at 1).
    for i in range(25):
        clock[0] += 0.01
        res = records.find(shared_records, "", f"ERR::{1000 + i * 7}")
        assert res and res[0]["record"] == f"core/doc/synthetic-doc-{i * 7:04d}"
    assert sig_calls == 1, f"expected _signature to be debounced, got {sig_calls} calls"

    # Once the TTL has elapsed, the next call re-stats exactly once.
    clock[0] += records.DEFAULT_STAT_TTL_SECONDS + 0.1
    assert records.find(shared_records, "", "SVC_QUEUE_0001")
    assert sig_calls == 2

    # clear_cache() forces immediate re-stat on the next call.
    records.clear_cache()
    records.find(shared_records, "", "SVC_QUEUE_0001")
    assert sig_calls == 3


def test_an_unreadable_record_costs_one_parse_and_does_not_stop_concept_search(
    tmp_path, monkeypatch
):
    concepts = tmp_path / "concepts"
    shared_records = tmp_path / "records"
    cite = _write_doc_record(
        shared_records / "core", "core", "good", "v1",
        sections=[("s1", "Codes", "Handles CLEAROBSORTLOCATION.")],
    )
    _write_doc_record(shared_records / "core", "core", "broken", "v1")
    broken = shared_records / "core" / "documents" / "broken" / "v1" / "record.yaml"
    broken.write_text(": : not yaml [", encoding="utf-8")
    _write_card(concepts, "core/good-card", title="Good Card", sources=[cite])
    _write_card(concepts, "core/other", title="Other Card about CLEAROBSORTLOCATION usage")

    builds = 0
    real_build = records._build

    def counting_build(roots):
        nonlocal builds
        builds += 1
        return real_build(roots)

    monkeypatch.setattr(records, "_build", counting_build)
    clock = [1000.0]
    monkeypatch.setattr(records.time, "monotonic", lambda: clock[0])

    def search():
        return [h["id"] for h in tools.find_concepts(concepts, "CLEAROBSORTLOCATION",
                                                     records_dir=shared_records)]

    assert search() == ["core/other"]
    clock[0] += records.DEFAULT_STAT_TTL_SECONDS + 1
    assert search() == ["core/other"]
    assert builds == 1

    with pytest.raises(RecordError):
        records.find(shared_records, "", "CLEAROBSORTLOCATION")
    assert builds == 1

    _write_doc_record(shared_records / "core", "core", "broken", "v1")
    clock[0] += records.DEFAULT_STAT_TTL_SECONDS + 1
    assert set(search()) == {"core/other", "core/good-card"}
    assert builds == 2


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
def test_a_record_file_that_cannot_be_read_is_tried_again_after_its_mode_is_fixed(tmp_path):
    shared_records = tmp_path / "records"
    _write_doc_record(
        shared_records / "core", "core", "locked", "v1",
        sections=[("s1", "Codes", "Handles CLEAROBSORTLOCATION.")],
    )
    header = shared_records / "core" / "documents" / "locked" / "v1" / "record.yaml"
    header.chmod(0)
    try:
        with pytest.raises(RecordError):
            records.find(shared_records, "", "CLEAROBSORTLOCATION")
    finally:
        header.chmod(0o644)

    hits = records.find(shared_records, "", "CLEAROBSORTLOCATION")
    assert [h["id"] for h in hits] == ["core/doc/locked@v1#s1"]
