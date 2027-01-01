"""The gap map: what a corpus lacks or holds weakly, built from the corpus itself with no model.
Every file here is invented."""
import json
import shutil

import pytest
import yaml

from hive.apispec.run import build
from hive.ingest.cli import main
from hive.ingest.jobs import JobStore
from hive.ingest.placement.corpus import PlacementError
from hive.ingest.placement.gaps import find_gaps
from tests.ingest import builders as b
from tests.ingest import corpusbuild as c
from tests.ingest.test_server import drive

LONG = " ".join(["The import reads each gear from the queue and stores it."] * 40)


def jsonl(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def taxonomy(path, *ids):
    path.write_text(yaml.safe_dump({"concepts": [{"id": i, "title": i} for i in ids]}),
                    encoding="utf-8")


@pytest.fixture
def root(tmp_path):
    root = c.corpus(tmp_path / "corpus")
    c.card(root, c.SHARED_CARD, LONG, product="gear")
    c.card(root, "gear/gear-note", "A gear note.", product="gear")
    c.card(root, "gear/gear-open", f"{LONG} To be confirmed: the retry time.", product="gear")
    c.memory(root, c.COUNT_CARD, "A cycle count starts from the count screen.", open_items=["N1"])
    taxonomy(root / "taxonomy.gear.inbound.yaml", "gear-import", "gear-sorting", "gear-note")
    taxonomy(root / "taxonomy.gear.draft.yaml", "gear-never")
    jsonl(root / "concepts" / "gear-api" / "db" / "gaps.jsonl", [
        {"component": "bolt", "path": "/a", "gaps": ["no-example"]},
        {"component": "bolt", "path": "/b", "gaps": ["inferred-body", "no-example"]},
        {"component": "nut", "path": "/c", "gaps": []}])
    jsonl(root / "eval" / "gear_qa.jsonl", [
        {"id": "q1", "expected_card_ids": [c.SHARED_CARD], "expected_product": "gear"},
        {"id": "q2", "expected_card_ids": [c.SHARED_CARD], "expected_product": "gear",
         "card_gap": True},
        {"id": "q3", "expected_card_ids": ["gear/gear-sorting"], "expected_product": "gear"},
        {"id": "q4", "expected_card_ids": [c.SHARED_CARD], "expected_product": "gear",
         "answer_type": "not-documented"}])
    return root


def report(root, rows):
    path = root / ".data" / "eval" / "report-progressive-gear_qa.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"rows": rows}), encoding="utf-8")


def sources(root, scope=None, **more):
    return find_gaps(str(root), scope, **more)["sources"]


def listed(group):
    return group["listed"]


def test_topics_of_a_taxonomy_with_no_card_or_a_thin_card(root):
    found = sources(root)["taxonomy"]

    assert (found["files"], found["topics"]) == (1, 3)
    assert listed(found["no_card"]) == ["gear/gear-sorting"]
    assert listed(found["thin"]) == [{"card": "gear/gear-note", "words": 3}]


def test_api_operations_with_gaps_are_counted_by_kind(root):
    found = sources(root)["api_gaps"]

    assert (found["files"], found["operations"], found["with_gaps"]) == (1, 3, 2)
    assert found["kinds"] == {"no-example": 2, "inferred-body": 1}
    assert listed(found["components"]) == [{"component": "gear-api/bolt", "with_gaps": 2}]


def test_api_gaps_of_records_that_hive_apispec_wrote(tmp_path):
    """The writer also lists a skipped file and a value it left out, and names no component."""
    def read(tag, **more):
        return {"get": {"tags": [tag], "responses": {"200": {"description": "ok"}}, **more}}

    token = {"name": "Authorization", "in": "header", "schema": {"type": "string"},
             "example": "Bearer q7Lm2Xr9Tz4Kp8Wd3Nf6"}
    b.write(tmp_path / "specs" / "api.json", json.dumps({
        "openapi": "3.0.3", "info": {"title": "Gears", "version": "1"},
        "paths": {"/bolts": read("Bolts", parameters=[token]), "/nuts": read("Nuts")}}))
    b.write(tmp_path / "specs" / "notes.txt", "Not a specification.")
    root = c.corpus(tmp_path / "corpus")
    report = build(tmp_path / "specs", root / "concepts" / "gear" / "api", "gear")
    assert (report.skipped, report.values_left_out) == (1, 1)

    found = sources(root)["api_gaps"]

    assert (found["operations"], found["with_gaps"]) == (2, 2)
    assert found["kinds"]["no-description"] == 2
    components = listed(found["components"])
    assert [entry["with_gaps"] for entry in components] == [1, 1]
    # Each component is the id of the module record that holds the operation.
    held = [(root / "concepts" / f"{entry['component']}.md").read_text(encoding="utf-8")
            for entry in components]
    assert "/bolts" in held[0] and "/nuts" in held[1]


def test_cards_with_an_open_question_are_listed(root):
    found = sources(root)["open_questions"]

    assert found["cards"]["count"] == 2
    assert listed(found["cards"]) == [c.COUNT_CARD, "gear/gear-open"]
    assert found["folders"] == {"clients/acme": 1, "gear": 1}


def test_a_word_that_only_looks_like_a_marker_is_no_open_question(root):
    c.card(root, "gear/gear-list", f"{LONG} The todo list screen shows each task.")

    assert "gear/gear-list" not in listed(sources(root)["open_questions"]["cards"])


def test_eval_questions_without_a_stored_report_show_what_the_sets_say(root):
    found = sources(root)["eval_questions"]

    assert found["sets"]["gear_qa"] == {"questions": 4, "card_gap": 1, "missing_card": 1,
                                        "not_documented": 1, "verdicts": None}
    assert [q["id"] for q in listed(found["weak"])] == ["q2", "q3"]
    assert found["reports"] == 0


def test_a_stored_report_names_the_questions_answered_badly(root):
    report(root, [{"id": "q1", "correct": False, "select_hit": True},
                  {"id": "q2", "correct": True, "select_hit": True},
                  {"id": "q4", "correct": True, "select_hit": False}])

    found = sources(root)["eval_questions"]

    assert found["sets"]["gear_qa"]["verdicts"] == {"judged": 3, "wrong": 1, "card_missed": 1}
    weak = {q["id"]: q["why"] for q in listed(found["weak"])}
    assert weak["q1"] == ["answered wrong"] and weak["q4"] == ["expected card not selected"]
    assert found["reports"] == 1


@pytest.fixture
def with_records(tmp_path, root):
    """The corpus with a document record in the folder of the client, and a card that cites its
    first row."""
    store = JobStore(tmp_path / "jobs")
    job = c.table_record(store, tmp_path / "folder", [c.VENDOR, c.GEAR])
    shutil.copytree(store.directory / job / "documents", root / "clients/acme/documents")
    c.memory(root, c.VENDOR_CARD, "Vendors go to VENDORS_IN_Q.",
             sources=[{"kind": "record", "ref": c.row(1)}])
    return root


def counted(found):
    (client,) = found["memory_and_records"]["scopes"]
    return client


def test_client_memory_and_the_rows_that_no_card_cites_or_holds(with_records):
    found = sources(with_records, "acme")

    assert counted(found) == {"scope": "acme", "memory_cards": 2, "memory_cards_citing_a_record": 1,
                              "records": 1, "records_no_card_cites": 0, "rows": 2,
                              "rows_no_card_cites": 1, "rows_no_card_holds": 1,
                              "rows_without_identifier": 0}
    assert listed(found["memory_and_records"]["rows_no_card_holds"]) == [c.row(2)]


def test_a_scope_limits_the_map(root):
    client = sources(root, "acme")
    product = sources(root, "gear")

    assert client["taxonomy"]["topics"] == 0 and client["api_gaps"]["files"] == 0
    assert listed(client["open_questions"]["cards"]) == [c.COUNT_CARD]
    assert product["taxonomy"]["topics"] == 3
    assert listed(product["open_questions"]["cards"]) == ["gear/gear-open"]


def test_the_lists_stay_short_however_large_the_corpus_is(root):
    taxonomy(root / "taxonomy.gear.outbound.yaml", *[f"missing-{n}" for n in range(40)])

    found = sources(root)["taxonomy"]["no_card"]

    assert (found["count"], len(found["listed"]), found["not_listed"]) == (41, 10, 31)
    assert LONG not in json.dumps(find_gaps(str(root)))


@pytest.mark.parametrize("corpus", ["", " ", "/no/such/folder"])
def test_a_corpus_that_is_not_a_directory_is_refused(corpus):
    with pytest.raises(PlacementError, match="corpus"):
        find_gaps(corpus)


def test_a_folder_without_a_card_is_refused(tmp_path):
    (tmp_path / "empty" / "concepts").mkdir(parents=True)

    with pytest.raises(PlacementError, match="no card"):
        find_gaps(str(tmp_path / "empty"))


def test_an_unknown_scope_is_refused(root):
    with pytest.raises(PlacementError, match="scope"):
        find_gaps(str(root), "nobody")


def test_the_command_and_the_tool(root, tmp_path, capsys):
    assert main(["--jobs-dir", str(tmp_path / "jobs"), "gaps", str(root)]) == 0
    printed = json.loads(capsys.readouterr().out)

    _, (found, relative) = drive(tmp_path / "jobs", [
        ("find_gaps", {"corpus": str(root)}), ("find_gaps", {"corpus": "corpus"})])

    assert found == printed
    assert "absolute" in relative
