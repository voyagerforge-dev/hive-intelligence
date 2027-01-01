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

from hive.core.corpus import BULK_TABLE_ROWS
from hive.gen.records import RecordError
from hive.serve import records, tools
from hive.serve.config import Settings
from hive.serve.mcp_app import build_mcp
from hive.serve.resolver import _INDEX_CACHE
from tests.serve.test_semantic import FakeSystemOne, _layer, relevance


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

    # Missing, traversal, uncited, or unreadable cards fail closed with [].
    (concepts / "core/impossible-date.md").write_text(
        "---\ntitle: Scan\nsince: 2026-02-30\nsources: [core/doc/cited-spec]\n---\n\nText.\n")
    for bad_card in ("core/missing", "../outside/secret", "core/no-sources", "core/impossible-date", "   "):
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
    assert "card_id" in tools_by_name["find_records"].input_schema["properties"]

    # get_card overflow notice names card_id for scoped follow-up search.
    card_payload = anyio.run(lambda: mcp.call_tool("get_card", {"card_id": "core/mega"})).structured_content
    assert 'card_id="core/mega"' in card_payload["result"]

    # find_records via MCP scopes strictly to core/mega's cited records (excludes uncited).
    scoped_payload = anyio.run(
        lambda: mcp.call_tool("find_records", {"query": "SPEC_TOKEN_03", "card_id": "core/mega"})
    ).structured_content
    scoped_records = [h["record"] for h in scoped_payload["result"]]
    assert scoped_records[0] == "core/doc/spec-03"
    assert "core/doc/uncited" not in scoped_records

    # find_concepts via MCP propagates exact IDs from cited records.
    concept_payload = anyio.run(
        lambda: mcp.call_tool("find_concepts", {"query": "SPEC_TOKEN_03"})
    ).structured_content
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
    good_cite = _write_doc_record(
        shared_records / "core", "core", "good", "v1",
        sections=[("s1", "Codes", "Handles CLEAROBSORTLOCATION.")],
    )
    broken_cite = _write_doc_record(shared_records / "core", "core", "broken", "v1")
    broken = shared_records / "core" / "documents" / "broken" / "v1" / "record.yaml"
    broken.write_text(": : not yaml [", encoding="utf-8")
    _write_card(concepts, "core/good-card", title="Good Card", sources=[good_cite])
    _write_card(concepts, "core/broken-card", title="Broken Card", sources=[broken_cite])
    _write_card(concepts, "core/other", title="Other Card about CLEAROBSORTLOCATION usage")

    full_builds = 0
    real_build = records._build

    def counting_build(roots):
        nonlocal full_builds
        full_builds += 1
        return real_build(roots)

    cited_builds: list[str] = []
    real_cited_build = records._build_cited_record_exact_ids

    def counting_cited_build(locs, record_id):
        cited_builds.append(record_id)
        return real_cited_build(locs, record_id)

    monkeypatch.setattr(records, "_build", counting_build)
    monkeypatch.setattr(records, "_build_cited_record_exact_ids", counting_cited_build)
    clock = [1000.0]
    monkeypatch.setattr(records.time, "monotonic", lambda: clock[0])

    def search():
        return [h["id"] for h in tools.find_concepts(concepts, "CLEAROBSORTLOCATION",
                                                     records_dir=shared_records)]

    # Broken cited record does not stop concept search or healthy cited cards, and costs one parse.
    assert set(search()) == {"core/other", "core/good-card"}
    clock[0] += records.DEFAULT_STAT_TTL_SECONDS + 1
    assert set(search()) == {"core/other", "core/good-card"}
    assert full_builds == 0
    assert cited_builds.count("core/doc/broken") == 1

    # Full manifest search (`find_records`) also caches the broken record failure for one parse.
    with pytest.raises(RecordError):
        records.find(shared_records, "", "CLEAROBSORTLOCATION")
    clock[0] += records.DEFAULT_STAT_TTL_SECONDS + 1
    with pytest.raises(RecordError):
        records.find(shared_records, "", "CLEAROBSORTLOCATION")
    assert full_builds == 1

    # Once repaired on disk, both cited-record search and find_records recover.
    _write_doc_record(
        shared_records / "core", "core", "broken", "v1",
        sections=[("s1", "Fixed", "Now handles CLEAROBSORTLOCATION.")],
    )
    clock[0] += records.DEFAULT_STAT_TTL_SECONDS + 1
    assert set(search()) == {"core/other", "core/good-card", "core/broken-card"}
    assert cited_builds.count("core/doc/broken") == 2
    assert records.find(shared_records, "", "CLEAROBSORTLOCATION")
    assert full_builds == 2


# ---------------------------------------------------------------------------
# 5. Bulk table summary cap & lazy cited-record indexing
# ---------------------------------------------------------------------------

def _write_table_record(
    root: Path,
    namespace: str,
    name: str,
    version: str,
    *,
    sheets: list[dict],
    rows: list[dict],
    total_rows: int | None = None,
    source_files: list[str] | None = None,
) -> tuple[str, Path]:
    rec_id = f"{namespace}/table/{name}"
    cite = f"{rec_id}@{version}"
    rec_dir = root / "tables" / name / version
    rec_dir.mkdir(parents=True, exist_ok=True)
    header = {
        "type": "table-record",
        "id": rec_id,
        "version": version,
        "cite": cite,
        "source": {"files": source_files or [f"{name}.xlsx"]},
        "counts": {
            "sheets": len(sheets),
            "rows": total_rows if total_rows is not None else sum(int(s.get("rows") or 0) for s in sheets),
        },
        "sheets": sheets,
        "notes": [],
    }
    (rec_dir / "record.yaml").write_text(
        yaml.safe_dump(header, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    rows_path = rec_dir / "rows.jsonl"
    rows_path.write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )
    (rec_dir / "ledger.jsonl").write_text("", encoding="utf-8")
    return cite, rows_path


def test_query_without_exact_identifier_does_not_read_rows_jsonl(tmp_path, monkeypatch):
    from hive.serve.candidates import build_union
    from hive.serve.resolver import load_index

    concepts = tmp_path / "concepts"
    shared_records = tmp_path / "records"

    doc_cite = _write_doc_record(
        shared_records / "core",
        "core",
        "scan-guide",
        "v1",
        table_rows=[{"Parameter": "SCAN_DEPTH_LIMIT", "Value": "12", "Notes": "Queue depth."}],
    )
    table_cite, table_rows_path = _write_table_record(
        shared_records / "core",
        "core",
        "small-extract",
        "v1",
        sheets=[{
            "id": "items",
            "cite": "core/table/small-extract@v1#items",
            "name": "Items",
            "state": "visible",
            "rows": 2,
            "headers": [{"row": 1, "found_by": "first-row", "columns": {"A": "Code", "B": "Desc"}}],
        }],
        rows=[
            {"id": "core/table/small-extract@v1#items.r2", "sheet": "Items", "row": 2,
             "kind": "field", "fields": {"Code": "ITEM_CODE_01", "Desc": "Primary widget"}},
        ],
    )
    _write_card(
        concepts,
        "core/scan-overview",
        title="Inventory Scan Guide",
        description="Overview of inventory scanning steps.",
        body="General prose about scanning items into queues.\n",
        shareable=True,
        sources=[doc_cite, table_cite],
    )

    opened_rows: list[Path] = []
    real_open = Path.open

    def tracking_open(self: Path, *args, **kwargs):
        if self.name == "rows.jsonl":
            opened_rows.append(self)
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracking_open)

    # Plain prose query (no exact identifier): keyless find_concepts, semantic find_concepts,
    # find_concepts_with_reasons, and build_union must not open any rows.jsonl.
    query = "inventory scanning guide"
    hits = tools.find_concepts(concepts, query, records_dir=shared_records)
    assert hits and hits[0]["id"] == "core/scan-overview"

    explained = tools.find_concepts_with_reasons(concepts, query, records_dir=shared_records)
    assert explained["hits"] and explained["hits"][0]["id"] == "core/scan-overview"

    idx = load_index(concepts)
    union = build_union(idx, query, records_dir=shared_records)
    assert union and union[0]["id"] == "core/scan-overview"

    transport = FakeSystemOne(relevance(lambda _: 0.9))
    sem = tools.find_concepts(
        concepts, query, semantic=_layer(transport), records_dir=shared_records
    )
    assert sem["hits"] and sem["hits"][0]["id"] == "core/scan-overview"

    assert opened_rows == [], f"expected no rows.jsonl reads, saw {opened_rows}"
    assert table_rows_path.is_file()


def test_exact_identifier_query_indexes_only_records_cited_by_selected_cards(tmp_path, monkeypatch):
    concepts = tmp_path / "concepts"
    shared_records = tmp_path / "records"

    cited_doc = _write_doc_record(
        shared_records / "core",
        "core",
        "alpha-spec",
        "v1",
        sections=[("s1", "Rules", "Uses ALPHA_ONLY_TOKEN_42 for routing.")],
    )
    beta_table, _ = _write_table_record(
        shared_records / "core",
        "core",
        "beta-table",
        "v1",
        sheets=[{
            "id": "data",
            "cite": "core/table/beta-table@v1#data",
            "name": "Beta Data",
            "state": "visible",
            "rows": 2,
            "headers": [{"row": 1, "found_by": "first-row", "columns": {"A": "Code"}}],
        }],
        rows=[
            {"id": "core/table/beta-table@v1#data.r2", "sheet": "Beta Data", "row": 2,
             "kind": "field", "fields": {"Code": "BETA_TABLE_TOKEN_77"}},
        ],
    )
    _write_table_record(
        shared_records / "core",
        "core",
        "uncited-table",
        "v1",
        sheets=[{
            "id": "data",
            "cite": "core/table/uncited-table@v1#data",
            "name": "Uncited Data",
            "state": "visible",
            "rows": 5,
            "headers": [{"row": 1, "found_by": "first-row", "columns": {"A": "Code"}}],
        }],
        rows=[
            {"id": "core/table/uncited-table@v1#data.r2", "sheet": "Uncited Data", "row": 2,
             "kind": "field", "fields": {"Code": "UNCITED_TABLE_TOKEN_99"}},
        ],
    )

    _write_card(
        concepts,
        "alpha/routing",
        title="Alpha Routing",
        product="alpha",
        sources=[cited_doc],
    )
    _write_card(
        concepts,
        "beta/table-ref",
        title="Beta Table Reference",
        product="beta",
        sources=[beta_table],
    )

    touched: list[Path] = []
    real_open = Path.open
    real_read_text = Path.read_text

    def tracking_open(self: Path, *args, **kwargs):
        if shared_records in self.parents:
            touched.append(self)
        return real_open(self, *args, **kwargs)

    def tracking_read_text(self: Path, *args, **kwargs):
        if shared_records in self.parents:
            touched.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", tracking_open)
    monkeypatch.setattr(Path, "read_text", tracking_read_text)
    monkeypatch.setattr(
        records, "_build", lambda _roots: (_ for _ in ()).throw(AssertionError("full _build called"))
    )

    hits = tools.find_concepts(
        concepts, "ALPHA_ONLY_TOKEN_42", product="alpha", records_dir=shared_records
    )
    assert [h["id"] for h in hits] == ["alpha/routing"]

    # Neither the uncited table nor beta's out-of-scope table was opened or read.
    touched_names = {p.parent.parent.name for p in touched}
    assert touched_names == {"alpha-spec"}


def test_bulk_table_over_cap_is_summary_only_and_never_loads_rows_jsonl(tmp_path, monkeypatch):
    concepts = tmp_path / "concepts"
    shared_records = tmp_path / "records"

    row_count = BULK_TABLE_ROWS + 1
    bulk_cite, bulk_rows_path = _write_table_record(
        shared_records / "core",
        "core",
        "warehouse-extract",
        "v1",
        total_rows=row_count,
        source_files=["exports/quarterly-stock-extract.xlsx"],
        sheets=[{
            "id": "stock-ledger",
            "cite": "core/table/warehouse-extract@v1#stock-ledger",
            "name": "Stock Ledger",
            "state": "visible",
            "rows": row_count,
            "headers": [{
                "row": 1,
                "found_by": "first-row",
                "columns": {"A": "SKU_CATALOG_CODE", "B": "BIN_CAPACITY_LIMIT"},
            }],
        }],
        rows=[
            {"id": "core/table/warehouse-extract@v1#stock-ledger.r2", "sheet": "Stock Ledger",
             "row": 2, "kind": "field",
             "fields": {"SKU_CATALOG_CODE": "ZEBRA_CELL_SENTINEL_999", "BIN_CAPACITY_LIMIT": "42"}},
        ],
    )
    _write_card(
        concepts,
        "core/stock-extract-card",
        title="Quarterly Stock Overview",
        description="Summary card referencing the stock extract.",
        sources=[bulk_cite],
    )

    real_open = Path.open

    def forbid_bulk_rows_open(self: Path, *args, **kwargs):
        if self.resolve() == bulk_rows_path.resolve():
            raise AssertionError("bulk table rows.jsonl must never be opened")
        return real_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", forbid_bulk_rows_open)

    # Searchable by sheet name, header name, row count, and source file from record.yaml.
    for query in (
        "Stock Ledger",
        "SKU_CATALOG_CODE",
        "BIN_CAPACITY_LIMIT",
        str(row_count),
        "quarterly-stock-extract.xlsx",
    ):
        hits = records.find(shared_records, "", query)
        assert hits and hits[0]["id"] == bulk_cite, f"failed to find bulk table via {query!r}"
        assert hits[0]["preview"]["summary_only"] is True
        assert hits[0]["preview"]["row_count"] == row_count

    # Row-level values from rows.jsonl are NOT indexed.
    assert records.find(shared_records, "", "ZEBRA_CELL_SENTINEL_999") == []

    # find_concepts routes header exact IDs from record.yaml, never row-only tokens.
    assert tools.find_concepts(
        concepts, "SKU_CATALOG_CODE", records_dir=shared_records
    )[0]["id"] == "core/stock-extract-card"
    assert tools.find_concepts(
        concepts, "ZEBRA_CELL_SENTINEL_999", records_dir=shared_records
    ) == []

    # get_record on the whole bulk table returns summary only (no inlined rows).
    for mode in ("auto", "full", "outline"):
        whole = records.get(shared_records, "", bulk_cite, mode=mode)
        assert whole["found"] is True
        assert whole["summary_only"] is True
        assert whole["row_count"] == row_count
        assert whole["source_files"] == ["exports/quarterly-stock-extract.xlsx"]
        assert whole["sheets"][0]["name"] == "Stock Ledger"
        assert "rows" not in whole

    # get_record on a sheet of the bulk table returns sheet summary only (no inlined rows).
    sheet = records.get(shared_records, "", f"{bulk_cite}#stock-ledger")
    assert sheet["found"] is True
    assert sheet["type"] == "sheet"
    assert sheet["summary_only"] is True
    assert sheet["row_count"] == row_count
    assert sheet["name"] == "Stock Ledger"
    assert sheet["headers"]
    assert "rows" not in sheet

    # get_record on a row anchor of the bulk table refuses cleanly without reading rows.jsonl.
    row_res = records.get(shared_records, "", f"{bulk_cite}#stock-ledger.r2")
    assert row_res["found"] is False
    assert row_res["summary_only"] is True
    assert "10,000" in row_res["reason"]


def test_small_table_still_indexes_its_rows_and_honors_exact_cap_boundary(tmp_path):
    concepts = tmp_path / "concepts"
    shared_records = tmp_path / "records"

    small_cite, _ = _write_table_record(
        shared_records / "core",
        "core",
        "small-rates",
        "v1",
        sheets=[{
            "id": "rates",
            "cite": "core/table/small-rates@v1#rates",
            "name": "Rates",
            "state": "visible",
            "rows": 2,
            "headers": [{"row": 1, "found_by": "first-row", "columns": {"A": "Code", "B": "Rate"}}],
        }],
        rows=[
            {"id": "core/table/small-rates@v1#rates.r2", "sheet": "Rates", "row": 2,
             "kind": "field", "fields": {"Code": "SMALL_RATE_TOKEN_01", "Rate": "1.25"}},
            {"id": "core/table/small-rates@v1#rates.r3", "sheet": "Rates", "row": 3,
             "kind": "field", "fields": {"Code": "SMALL_RATE_TOKEN_02", "Rate": "2.50"}},
        ],
    )
    # Table with declared row count equal to the exact cap (10_000) is still indexed row-by-row.
    at_cap_cite, _ = _write_table_record(
        shared_records / "core",
        "core",
        "at-cap-rates",
        "v1",
        total_rows=BULK_TABLE_ROWS,
        sheets=[{
            "id": "rates",
            "cite": "core/table/at-cap-rates@v1#rates",
            "name": "Rates",
            "state": "visible",
            "rows": BULK_TABLE_ROWS,
            "headers": [{"row": 1, "found_by": "first-row", "columns": {"A": "Code"}}],
        }],
        rows=[
            {"id": "core/table/at-cap-rates@v1#rates.r2", "sheet": "Rates", "row": 2,
             "kind": "field", "fields": {"Code": "EXACT_CAP_ROW_TOKEN"}},
        ],
    )
    _write_card(
        concepts,
        "core/small-rates-card",
        title="Small Rates Card",
        sources=[small_cite],
    )

    hits = records.find(shared_records, "", "SMALL_RATE_TOKEN_01")
    assert hits and hits[0]["id"] == f"{small_cite}#rates.r2"

    cap_hits = records.find(shared_records, "", "EXACT_CAP_ROW_TOKEN")
    assert cap_hits and cap_hits[0]["id"] == f"{at_cap_cite}#rates.r2"

    concept_hits = tools.find_concepts(concepts, "SMALL_RATE_TOKEN_02", records_dir=shared_records)
    assert [h["id"] for h in concept_hits] == ["core/small-rates-card"]

    sheet = records.get(shared_records, "", f"{small_cite}#rates")
    assert sheet["found"] is True
    assert "summary_only" not in sheet
    assert len(sheet["rows"]) == 2

    row = records.get(shared_records, "", f"{small_cite}#rates.r2")
    assert row["found"] is True
    assert row["fields"]["Code"] == "SMALL_RATE_TOKEN_01"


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
