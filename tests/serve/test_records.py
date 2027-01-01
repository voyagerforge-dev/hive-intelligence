"""find_records and get_record: keyword search over the records of a corpus, and one element of one.

`tests/fixtures/records` is synthetic: two clients, one shared product. `alpha` holds a design
document in two versions, a mapping and a diagram.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from hive.serve import records, tools

FIXTURES = Path(__file__).parent / "fixtures" / "records"
SHARED, CLIENTS = FIXTURES / "shared", FIXTURES / "clients"
DESIGN = "alpha/doc/widget-design"
SPROCKET_ROW = f"{DESIGN}@v1.10#t1.r1"


@pytest.fixture(autouse=True)
def _fresh_index_cache():
    records.clear_cache()
    yield
    records.clear_cache()


def find(query, client="alpha", **kwargs):
    return records.find(SHARED, CLIENTS, query, client=client, **kwargs)


def get(record_id, client="alpha", **kwargs):
    return records.get(SHARED, CLIENTS, record_id, client=client, **kwargs)


# -- find_records -------------------------------------------------------------------------------

def test_a_question_finds_the_row_that_answers_it():
    first = find("sprocket queue name")[0]
    assert first["id"] == SPROCKET_ROW
    assert (first["type"], first["record"], first["version"], first["client"]) == (
        "row", DESIGN, "v1.10", "alpha")
    assert first["section"] == "Queue table"
    assert first["preview"]["Queue name"] == "WID_SPROCKET_QUEUE"


@pytest.mark.parametrize("query", [
    "WID_SPROCKET_QUEUE", "store sprocket batch", "StoreSprocketBatch",
])
def test_an_identifier_is_found_whole_or_in_parts(query):
    assert find(query)[0]["id"] == SPROCKET_ROW


def test_only_the_newest_version_of_a_record_is_searched():
    hits = find("sprocket spoke queue", limit=100)
    assert {hit["version"] for hit in hits if hit["record"] == DESIGN} == {"v1.10"}
    assert find("WID_SPOKE_QUEUE")[0]["id"] != f"{DESIGN}@v1.2#t1.r1"


@pytest.mark.parametrize("query, expected", [
    ("glossy widgets mapping", "alpha/mapping/colour-widget@sha-0a1b2c3d#colour-fields.r8"),
    ("paint jobs broker", "alpha/diagram/paint-flow@v1#e6"),
    ("paint curing", f"{DESIGN}@v1.10#paint-curing"),
    ("layout of the paint line", f"{DESIGN}@v1.10#fig01"),
    ("widget calibration", "widget/doc/handbook@v1#calibration"),
])
def test_each_kind_of_element_is_found(query, expected):
    assert find(query)[0]["id"] == expected


def test_a_pending_tracked_change_is_marked_and_deleted_text_is_not_searched():
    [hit] = [h for h in find("flange") if h["type"] == "row"]
    assert hit["pending_change"] is True
    assert "pending_change" not in find("WID_SPROCKET_QUEUE")[0]
    assert find("bearing") == []
    assert find("ten minutes")[0]["preview"].startswith("A painted widget cures")


@pytest.mark.parametrize("client, seen", [
    (None, {"widget/doc/handbook"}),
    ("alpha", {"widget/doc/handbook", DESIGN, "alpha/mapping/colour-widget",
               "alpha/diagram/paint-flow"}),
    ("beta", {"widget/doc/handbook", "beta/doc/gadget-design"}),
    ("nobody", {"widget/doc/handbook"}),
    ("../clients/alpha", {"widget/doc/handbook"}),
])
def test_a_client_record_is_found_only_in_the_context_of_its_client(client, seen):
    query = "sprocket gear widget paint broker gloss calibrate gadget"
    assert {hit["record"] for hit in find(query, client=client, limit=100)} == seen


def test_hits_can_be_kept_to_one_kind_or_one_record():
    assert {h["record"] for h in find("sprocket gear gloss", kind="mapping", limit=100)} <= {
        "alpha/mapping/colour-widget"}
    assert find("sprocket", record="widget/doc/handbook")[0]["record"] == "widget/doc/handbook"
    assert {h["record"] for h in find("sprocket", record=DESIGN, limit=100)} == {DESIGN}


@pytest.mark.parametrize("kwargs", [{"kind": "card"}, {"limit": 0}, {"limit": 101}])
def test_a_search_that_cannot_be_carried_out_is_refused(kwargs):
    with pytest.raises(ValueError):
        find("sprocket", **kwargs)


def test_a_query_with_no_words_finds_nothing():
    assert find("what is the") == []


def test_records_are_off_when_no_setting_names_them(monkeypatch):
    monkeypatch.chdir(CLIENTS)
    assert records.find("", "", "sprocket", client="alpha") == []


def test_shared_records_that_are_empty_for_now_leave_client_records_readable(tmp_path):
    assert records.find(tmp_path, CLIENTS, "sprocket queue name", client="alpha")[0]["id"] == (
        SPROCKET_ROW)
    assert records.get(tmp_path, CLIENTS, SPROCKET_ROW, client="alpha")["found"] is True
    missing = records.get(tmp_path, CLIENTS, "widget/doc/handbook@v1", client="alpha")
    assert missing["found"] is False


@pytest.mark.parametrize("clients", ["/dev/null", "/dev/null/missing"])
def test_a_clients_setting_that_names_no_directory_leaves_shared_records_readable(clients):
    hits = records.find(SHARED, clients, "widget calibration", client="alpha")
    assert hits[0]["id"] == "widget/doc/handbook@v1#calibration"
    assert records.get(SHARED, clients, hits[0]["id"], client="alpha")["found"] is True
    assert records.get(SHARED, clients, SPROCKET_ROW, client="alpha")["found"] is False


def test_a_change_on_disk_is_seen_after_clear_cache_or_stat_ttl(tmp_path, monkeypatch):
    shutil.copytree(FIXTURES, tmp_path / "records")
    shared, clients = tmp_path / "records" / "shared", tmp_path / "records" / "clients"
    clock = [100.0]
    monkeypatch.setattr(records.time, "monotonic", lambda: clock[0])

    assert records.find(shared, clients, "sprocket", client="beta", record="beta/doc/gadget-design")
    shutil.rmtree(clients / "beta" / "documents")

    # Within the stat TTL, warm calls reuse the cached index without re-walking disk.
    clock[0] += records.DEFAULT_STAT_TTL_SECONDS / 2
    assert records.find(shared, clients, "sprocket", client="beta", record="beta/doc/gadget-design")

    # Once the stat TTL expires, the disk change is detected and the index rebuilds.
    clock[0] += records.DEFAULT_STAT_TTL_SECONDS + 0.1
    assert not records.find(shared, clients, "sprocket", client="beta",
                            record="beta/doc/gadget-design")

    # clear_cache() always invalidates immediately regardless of TTL.
    shutil.copytree(FIXTURES / "clients" / "beta" / "documents", clients / "beta" / "documents")
    assert not records.find(shared, clients, "sprocket", client="beta",
                            record="beta/doc/gadget-design")
    records.clear_cache()
    assert records.find(shared, clients, "sprocket", client="beta", record="beta/doc/gadget-design")


# -- get_record ---------------------------------------------------------------------------------

def test_a_row_comes_with_its_fields():
    found = get(SPROCKET_ROW)
    assert found["found"] is True
    assert found["type"] == "row"
    assert found["fields"] == {"Part": "sprocket", "Queue name": "WID_SPROCKET_QUEUE",
                               "Handler": "StoreSprocketBatch"}
    assert found["section"] == {"id": "queue-table", "title": "Queue table"}
    assert (found["version"], found["newest_versions"], found["versions"]) == (
        "v1.10", ["v1.10"], ["v1.2", "v1.10"])


def test_an_older_version_still_resolves_and_names_the_newest():
    found = get(f"{DESIGN}@v1.2#t1.r1")
    assert found["fields"]["Queue name"] == "WID_SPOKE_QUEUE"
    assert found["newest_versions"] == ["v1.10"]


@pytest.mark.parametrize("client", [None, "beta", "../clients/alpha"])
def test_a_client_record_resolves_only_in_the_context_of_its_client(client):
    found = get(SPROCKET_ROW, client=client)
    assert found == {"id": SPROCKET_ROW, "found": False,
                     "reason": "there is no record alpha/doc/widget-design"}


@pytest.mark.parametrize("record_id, said", [
    (f"{DESIGN}@v1.10#t9.r9", "no element"),
    (f"{DESIGN}@v2.0#t1.r1", "no version v2.0"),
    ("alpha/doc/made-up@v1#t1.r1", "no record"),
    ("alpha/doc/..@v1", "no record"),
    (f"{DESIGN}@..#t1.r1", "no version"),
    ("widget/calibration-routine", "not a record id"),
    (f"{DESIGN}#t1.r1", "not a record id"),
])
def test_what_does_not_resolve_says_why(record_id, said):
    found = get(record_id)
    assert found["found"] is False and said in found["reason"]


def test_a_section_comes_with_its_text_and_its_subsections():
    found = get(f"{DESIGN}@v1.10#queue-table")
    assert "WID_SPROCKET_QUEUE" in found["text"] and "{++five++}" in found["text"]
    assert found["subsections"] == [
        {"id": f"{DESIGN}@v1.10#paint-curing", "title": "Paint curing"}]
    assert found["pending_change"] is True
    assert "next_offset" not in found


def test_a_section_too_long_for_one_answer_is_paged_and_loses_nothing():
    record_id = f"{DESIGN}@v1.10#queue-table"
    own = get(record_id, max_chars=10_000)["text"].split("\n\n### ")[0]
    pages, offset = [], 0
    while offset is not None:
        page = get(record_id, offset=offset, max_chars=120)
        assert len(page["text"]) <= 120 and page["subsections"]
        pages.append(page["text"])
        offset = page.get("next_offset")
    assert "".join(pages) == own


def test_a_table_comes_as_markdown_by_default_and_json_on_request():
    # Default table_format="markdown" renders a compact pipe table, row id first, with paging.
    md = get(f"{DESIGN}@v1.10#t1")
    assert md["columns"] == ["Part", "Queue name", "Handler"]
    assert md["table_format"] == "markdown"
    assert md["row_count"] == 4
    assert "rows" not in md
    assert "| row | Part | Queue name | Handler |" in md["text"]
    assert "| t1.r1 | sprocket | WID_SPROCKET_QUEUE | StoreSprocketBatch |" in md["text"]
    assert "| t1.r4 | " in md["text"]
    assert "next_offset" not in md
    md_pages, offset = [], 0
    while offset is not None:
        page = get(f"{DESIGN}@v1.10#t1", offset=offset, max_chars=120)
        assert page["table_format"] == "markdown" and page["row_count"] == 4
        assert page["text"].startswith("| row | Part | Queue name | Handler |\n|---|---|---|---|\n")
        md_pages.append(page["text"])
        offset = page.get("next_offset")
    assert len(md_pages) > 1
    assert sum(len(p.splitlines()) - 2 for p in md_pages) == 4

    # Explicit table_format="json" preserves the raw JSON row array verbatim with paging.
    found = get(f"{DESIGN}@v1.10#t1", table_format="json")
    assert found["columns"] == ["Part", "Queue name", "Handler"]
    assert found["table_format"] == "json"
    assert [row["id"] for row in found["rows"]] == [f"{DESIGN}@v1.10#t1.r{n}" for n in range(1, 5)]
    ids, offset = [], 0
    while offset is not None:
        page = get(f"{DESIGN}@v1.10#t1", offset=offset, max_chars=200, table_format="json")
        assert page["row_count"] == 4 and page["rows"]
        ids += [row["id"] for row in page["rows"]]
        offset = page.get("next_offset")
    assert ids == [row["id"] for row in found["rows"]]


def test_two_column_table_renders_as_key_value_bullets_in_markdown_mode(tmp_path):
    doc_dir = tmp_path / "shared" / "widget" / "documents" / "params" / "v1"
    doc_dir.mkdir(parents=True)
    (doc_dir / "record.yaml").write_text(
        "type: document-record\n"
        "id: widget/doc/params\n"
        "version: v1\n"
        "cite: widget/doc/params@v1\n"
        "source:\n  files: [params.md]\n"
        "sections:\n- id: settings\n  cite: widget/doc/params@v1#settings\n  title: Settings\n  level: 1\n  parent: null\n"
        "tables:\n- id: t1\n  cite: widget/doc/params@v1#t1\n  section: settings\n  rows: 2\n  columns: [Parameter, Default]\n  caption: Core settings\n"
        "figures: []\n",
        encoding="utf-8",
    )
    (doc_dir / "text.md").write_text(
        "---\nid: widget/doc/params\n---\n\n## 1 Settings {#settings}\n\nTable t1 {#t1}\n",
        encoding="utf-8",
    )
    (doc_dir / "rows.jsonl").write_text(
        json.dumps({"id": "widget/doc/params@v1#t1.r1", "table": "t1", "row": 1,
                    "section": "settings", "fields": {"Parameter": "service.param.depth", "Default": "5"}}) + "\n"
        + json.dumps({"id": "widget/doc/params@v1#t1.r2", "table": "t1", "row": 2,
                      "section": "settings", "fields": {"Parameter": "onError", "Default": "RESET_ON_ERROR"}}) + "\n",
        encoding="utf-8",
    )
    (doc_dir / "ledger.jsonl").write_text("", encoding="utf-8")

    md = records.get(tmp_path / "shared", "", "widget/doc/params@v1#t1")
    assert md["found"] is True
    assert md["table_format"] == "markdown"
    assert md["text"] == "- [t1.r1] service.param.depth: 5\n- [t1.r2] onError: RESET_ON_ERROR"

    multi = records.get(tmp_path / "shared", "", "widget/doc/params@v1", sections=["t1"])
    assert multi["found"] is True
    assert multi["text"].endswith(
        "Columns: Parameter, Default\n"
        "- [t1.r1] service.param.depth: 5\n- [t1.r2] onError: RESET_ON_ERROR")

    raw = records.get(tmp_path / "shared", "", "widget/doc/params@v1#t1", table_format="json")
    assert raw["table_format"] == "json"
    assert len(raw["rows"]) == 2
    assert raw["rows"][0]["fields"]["Parameter"] == "service.param.depth"


def test_get_record_mode_auto_inlines_small_doc_and_falls_back_to_outline_for_large_doc(tmp_path):
    # Small document (<= 16 KB): mode="auto" returns full clean body AND outline in 1 call.
    small = get(f"{DESIGN}@v1.10")
    assert small["found"] is True
    assert small["inline_full"] is True
    assert small["text_bytes"] == len(small["text"].encode("utf-8"))
    assert small["text"].startswith("## 1 Purpose {#purpose}")
    assert "type: document" not in small["text"]  # YAML frontmatter stripped
    assert len(small["sections"]) == 3 and len(small["tables"]) == 1

    # mode="outline" preserves outline-only response (no inlined text).
    outline = get(f"{DESIGN}@v1.10", mode="outline")
    assert "text" not in outline and "inline_full" not in outline
    assert len(outline["sections"]) == 3 and outline["text_bytes"] == small["text_bytes"]

    # Large document (> 16 KB): mode="auto" returns outline + text_bytes + inline_full=False + hint.
    doc_dir = tmp_path / "shared" / "widget" / "documents" / "large-spec" / "v1"
    doc_dir.mkdir(parents=True)
    big_para = "Parameter detail line for throughput calibration.\n" * 400  # ~20 KB
    body = f"## 1 Overview {{#overview}}\n\n{big_para}\n## 2 Details {{#details}}\n\nFinal note.\n"
    (doc_dir / "record.yaml").write_text(
        "type: document-record\n"
        "id: widget/doc/large-spec\n"
        "version: v1\n"
        "cite: widget/doc/large-spec@v1\n"
        "source:\n  files: [large-spec.md]\n"
        "sections:\n"
        "- id: overview\n  cite: widget/doc/large-spec@v1#overview\n  title: Overview\n  level: 1\n  parent: null\n"
        "- id: details\n  cite: widget/doc/large-spec@v1#details\n  title: Details\n  level: 1\n  parent: null\n"
        "tables: []\nfigures: []\n",
        encoding="utf-8",
    )
    (doc_dir / "text.md").write_text(f"---\nid: widget/doc/large-spec\n---\n\n{body}", encoding="utf-8")
    (doc_dir / "rows.jsonl").write_text("", encoding="utf-8")
    (doc_dir / "ledger.jsonl").write_text("", encoding="utf-8")

    auto_large = records.get(tmp_path / "shared", "", "widget/doc/large-spec@v1")
    assert auto_large["found"] is True
    assert auto_large["inline_full"] is False
    assert "text" not in auto_large
    assert auto_large["text_bytes"] == len(body.encode("utf-8"))
    assert auto_large["text_bytes"] > 16_000
    assert "mode='full'" in auto_large["hint"] and "sections=[...]" in auto_large["hint"]
    assert [s["id"] for s in auto_large["sections"]] == [
        "widget/doc/large-spec@v1#overview", "widget/doc/large-spec@v1#details"
    ]

    # mode="full" pages the complete frontmatter-stripped body without loss.
    pages, offset = [], 0
    while offset is not None:
        page = records.get(
            tmp_path / "shared", "", "widget/doc/large-spec@v1",
            mode="full", offset=offset, max_chars=8000,
        )
        assert page["found"] is True
        assert len(page["text"]) <= 8000
        pages.append(page["text"])
        offset = page.get("next_offset")
    assert len(pages) >= 3
    assert "".join(pages) == body


@pytest.mark.parametrize("size, inlined", [(16 * 1024, True), (16 * 1024 + 1, False)])
def test_auto_mode_inlines_a_body_of_up_to_16_kib_and_no_more(tmp_path, size, inlined):
    doc_dir = tmp_path / "shared" / "widget" / "documents" / "edge" / "v1"
    doc_dir.mkdir(parents=True)
    (doc_dir / "record.yaml").write_text(
        "type: document-record\nid: widget/doc/edge\nversion: v1\ncite: widget/doc/edge@v1\n"
        "source:\n  files: [edge.md]\nsections: []\ntables: []\nfigures: []\n",
        encoding="utf-8",
    )
    head = "## 1 Edge {#edge}\n\n"
    body = head + "x" * (size - len(head) - 1) + "\n"
    assert len(body.encode("utf-8")) == size
    (doc_dir / "text.md").write_text(f"---\nid: widget/doc/edge\n---\n\n{body}", encoding="utf-8")
    (doc_dir / "rows.jsonl").write_text("", encoding="utf-8")
    (doc_dir / "ledger.jsonl").write_text("", encoding="utf-8")

    found = records.get(tmp_path / "shared", "", "widget/doc/edge@v1")
    assert found["inline_full"] is inlined
    assert ("text" in found) is inlined
    assert found["text_bytes"] == size


def test_get_record_multi_section_fetch_order_truncation_unknown_and_scope():
    # Fetches multiple sections + table in requested order with per-element headers.
    multi = get(f"{DESIGN}@v1.10", sections=["purpose", "paint-curing", "t1"])
    assert multi["found"] is True
    assert multi["type"] == "sections"
    assert multi["sections_returned"] == ["purpose", "paint-curing", "t1"]
    assert multi["table_format"] == "markdown"
    assert "truncated_sections" not in multi
    assert "unknown_sections" not in multi
    text = multi["text"]
    assert text.index("#purpose") < text.index("#paint-curing") < text.index("#t1")
    assert "| t1.r1 | sprocket | WID_SPROCKET_QUEUE | StoreSprocketBatch |" in text

    # Same call with table_format="json" renders table as JSON inside multi-section response.
    multi_json = get(f"{DESIGN}@v1.10", sections=["purpose", "t1"], table_format="json")
    assert multi_json["table_format"] == "json"
    assert '"WID_SPROCKET_QUEUE"' in multi_json["text"]

    # Budget overflow reports truncated_sections accurately.
    tight = get(f"{DESIGN}@v1.10", sections=["purpose", "queue-table", "t1"], max_chars=180)
    assert tight["found"] is True
    assert len(tight["text"]) <= 180
    assert tight["sections_returned"] == ["purpose"]
    assert tight["truncated_sections"] == ["queue-table", "t1"]

    # Partial unknown sections reported cleanly alongside valid sections.
    partial = get(f"{DESIGN}@v1.10", sections=["purpose", "no-such-section"])
    assert partial["found"] is True
    assert partial["sections_returned"] == ["purpose"]
    assert partial["unknown_sections"] == ["no-such-section"]

    # All unknown sections return found=False with unknown_sections.
    all_unknown = get(f"{DESIGN}@v1.10", sections=["ghost-1", "ghost-2"])
    assert all_unknown["found"] is False
    assert all_unknown["unknown_sections"] == ["ghost-1", "ghost-2"]

    # Only bare section and table ids are accepted: other elements and prefixed spellings are not.
    mixed = get(f"{DESIGN}@v1.10", sections=["purpose", "t1.r1"])
    assert mixed["sections_returned"] == ["purpose"]
    assert mixed["unsupported_sections"] == ["t1.r1"]
    prefixed = get(f"{DESIGN}@v1.10", sections=["#purpose", f"{DESIGN}@v1.10#purpose"])
    assert prefixed["found"] is False
    assert prefixed["unknown_sections"] == ["#purpose", f"{DESIGN}@v1.10#purpose"]

    # Out-of-scope client record with sections=[...] never leaks existence.
    out_of_scope = get(f"{DESIGN}@v1.10", client="beta", sections=["purpose"])
    assert out_of_scope == {"id": f"{DESIGN}@v1.10", "found": False,
                            "reason": "there is no record alpha/doc/widget-design"}


def test_multi_section_fetch_keeps_unrequested_subsections_of_a_requested_parent(tmp_path):
    shutil.copytree(FIXTURES, tmp_path / "records")
    shared, clients = tmp_path / "records" / "shared", tmp_path / "records" / "clients"
    version = clients / "alpha" / "documents" / "widget-design" / "v1.10"
    header = (version / "record.yaml").read_text(encoding="utf-8")
    cite = f"{DESIGN}@v1.10#drying"
    (version / "record.yaml").write_text(header.replace(
        "tables:\n", f"- id: drying\n  cite: {cite}\n  number: '4.2'\n  title: Drying\n"
                      "  level: 2\n  parent: queue-table\ntables:\n", 1), encoding="utf-8")
    with (version / "text.md").open("a", encoding="utf-8") as text:
        text.write("\n\n### 4.2 Drying {#drying}\n\nRacks hold widgets overnight.\n")

    def multi(sections):
        return records.get(shared, clients, f"{DESIGN}@v1.10", client="alpha",
                           sections=sections)["text"]

    only_parent_and_one_child = multi(["queue-table", "drying"])
    assert "Each part has one queue." in only_parent_and_one_child
    assert "A painted widget cures" in only_parent_and_one_child
    assert only_parent_and_one_child.count("Racks hold widgets overnight.") == 1
    parent_block = only_parent_and_one_child.split("=== ")[1]
    assert "A painted widget cures" in parent_block
    assert "Racks hold widgets overnight." not in parent_block

    both_children = multi(["queue-table", "paint-curing", "drying"])
    assert both_children.count("A painted widget cures") == 1
    assert both_children.count("Racks hold widgets overnight.") == 1


@pytest.mark.parametrize("kwargs", [
    {"mode": "raw"},
    {"table_format": "csv"},
    {"sections": []},
    {"sections": ["   "]},
])
def test_get_record_rejects_invalid_new_parameters(kwargs):
    with pytest.raises(ValueError):
        get(f"{DESIGN}@v1.10", **kwargs)


def test_get_record_rejects_sections_combined_with_anchor():
    with pytest.raises(ValueError, match="anchor"):
        get(f"{DESIGN}@v1.10#purpose", sections=["purpose"])


@pytest.mark.parametrize("record_id, parts", [
    (f"{DESIGN}@v1.10", ("sections", "tables", "figures")),
    ("alpha/diagram/paint-flow@v1", ("nodes", "edges", "labels", "table_rows", "mermaid")),
])
def test_an_outline_too_long_for_one_answer_is_paged_and_loses_nothing(record_id, parts):
    whole = get(record_id)
    assert "next_offset" not in whole
    pages, offset = [], 0
    while offset is not None:
        page = get(record_id, offset=offset, max_chars=1)
        assert sum(bool(page[part]) for part in parts) == 1
        pages.append(page)
        offset = page.get("next_offset")
    assert len(pages) > 1
    for part in parts:
        joined = whole[part][:0]
        for page in pages:
            joined += page[part]
        assert joined == whole[part]


def test_a_negative_offset_is_refused():
    with pytest.raises(ValueError, match="offset"):
        get(SPROCKET_ROW, offset=-1)


@pytest.mark.parametrize("record_id, kind, holds", [
    (f"{DESIGN}@v1.10", "record", "queue-table"),
    (f"{DESIGN}@v1.10#t1.r0", "column row", "Queue name"),
    (f"{DESIGN}@v1.10#fig01", "figure", "Paint booth"),
    ("alpha/mapping/colour-widget@sha-0a1b2c3d", "record", "colour-fields"),
    ("alpha/mapping/colour-widget@sha-0a1b2c3d#colour-fields", "sheet", "MatteControlled"),
    ("alpha/mapping/colour-widget@sha-0a1b2c3d#colour-fields.r8", "sheet row",
     "GLOSS_CODE"),
    ("alpha/diagram/paint-flow@v1", "record", "Paint broker"),
    ("alpha/diagram/paint-flow@v1#n3", "node", "Paint planner"),
    ("alpha/diagram/paint-flow@v1#e6", "edge", "Paint broker"),
    ("alpha/diagram/paint-flow@v1#title", "label", "Paint flow"),
])
def test_each_element_comes_with_what_it_holds(record_id, kind, holds):
    found = get(record_id)
    assert found["found"] is True, found
    assert found["type"] == kind
    assert holds in json.dumps(found)


def test_a_record_that_cannot_be_read_is_an_error_not_an_empty_answer(tmp_path):
    shutil.copytree(FIXTURES, tmp_path / "records")
    clients = tmp_path / "records" / "clients"
    (clients / "beta/documents/gadget-design/v1/rows.jsonl").write_text("not json\n")
    with pytest.raises(ValueError, match="cannot be read as a record"):
        records.find("", clients, "sprocket", client="beta")
    with pytest.raises(ValueError, match="cannot be read as a record"):
        records.get("", clients, "beta/doc/gadget-design@v1#t1.r1", client="beta")


# -- records stay out of the card index ---------------------------------------------------------

@pytest.mark.parametrize("client", [None, "alpha", "beta"])
def test_records_are_never_listed_as_concepts(client):
    corpus = Path(__file__).parent / "fixtures" / "corpus"
    listed = tools.list_concepts(corpus / "concepts", CLIENTS, client=client)
    assert listed and not [c for c in listed if c["id"].startswith("clients/")]


def test_a_record_inside_the_concept_tree_is_not_a_concept(tmp_path):
    concepts = tmp_path / "concepts"
    shutil.copytree(SHARED / "widget" / "documents", concepts / "widget" / "documents")
    (concepts / "widget" / "card.md").write_text("---\ntitle: A card\n---\nBody.\n")
    assert [c["id"] for c in tools.list_concepts(concepts)] == ["widget/card"]


@pytest.mark.parametrize("client", [None, "alpha"])
def test_the_card_tools_do_not_read_a_record_by_the_path_of_its_text(client):
    """A record is read by `get_record` alone, which applies the client rule."""
    corpus = Path(__file__).parent / "fixtures" / "corpus"
    path_id = "clients/alpha/documents/widget-design/v1.10/text"
    assert (CLIENTS / "alpha/documents/widget-design/v1.10/text.md").is_file()
    assert "No card found" in tools.get_card_text(corpus / "concepts", path_id, CLIENTS)
    found = tools.resolve_cards(corpus / "concepts", [path_id], clients_dir=CLIENTS, client=client)
    assert found["card_ids"] == [] and found["bundle"] == ""
