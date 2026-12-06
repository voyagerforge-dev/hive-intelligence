"""find_records and get_record: keyword search over the records of a corpus, and one element of one.

`tests/fixtures/records` is synthetic: two clients, one shared product. `alpha` holds a design
document in two versions, a mapping and a diagram.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from hiveserve import records, tools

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


def test_a_change_on_disk_is_seen_by_the_next_search(tmp_path):
    shutil.copytree(FIXTURES, tmp_path / "records")
    shared, clients = tmp_path / "records" / "shared", tmp_path / "records" / "clients"
    assert records.find(shared, clients, "sprocket", client="beta", record="beta/doc/gadget-design")
    shutil.rmtree(clients / "beta" / "documents")
    assert not records.find(shared, clients, "sprocket", client="beta",
                            record="beta/doc/gadget-design")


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


def test_a_table_comes_with_its_rows_and_is_paged():
    found = get(f"{DESIGN}@v1.10#t1")
    assert found["columns"] == ["Part", "Queue name", "Handler"]
    assert [row["id"] for row in found["rows"]] == [f"{DESIGN}@v1.10#t1.r{n}" for n in range(1, 5)]
    ids, offset = [], 0
    while offset is not None:
        page = get(f"{DESIGN}@v1.10#t1", offset=offset, max_chars=200)
        assert page["row_count"] == 4 and page["rows"]
        ids += [row["id"] for row in page["rows"]]
        offset = page.get("next_offset")
    assert ids == [row["id"] for row in found["rows"]]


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
