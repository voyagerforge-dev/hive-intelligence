"""The escalation ladder on the handler routing decision. Every file here is invented, and
Jev is a fake: no test reaches a network."""
import json
import os
import zipfile
from pathlib import Path

import pytest
from msoffcrypto.format.ooxml import OOXMLFile

from hive.gen.corrections import correction_to_record
from hive.gen.memory import memory_to_record
from hive.gen.systemone import (
    VALIDATED_MODEL_ID,
    SystemOnePermanent,
    SystemOneTransient,
    json_bytes,
)
from hive.ingest.excerpt import STATE_BYTES
from hive.ingest.handlers.base import FormatHandler
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import (
    PERSON_KINDS,
    Decision,
    LadderBug,
    LadderError,
    LadderStopped,
    Thresholds,
)
from hive.ingest.queues import (
    EXCERPT_BYTES,
    answer,
    pending,
    person_queue,
    report_card_override,
    report_failed_check,
    settle,
)
from hive.ingest.registry import Registry
from hive.ingest.routing import decide
from hive.ingest.scan import scan_folder
from hive.ingest.summary import coverage
from tests.ingest import builders as b

FLOORS = Thresholds(act=0.9, lean=0.6)


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


@pytest.fixture
def root(tmp_path):
    return tmp_path / "folder"


def scanned(store, root):
    return scan_folder(root, store)["job"]


def run(store, job, jev=b.no_jev):
    return decide(store, job, jev, thresholds=FLOORS)


def entries(store, job):
    return {e["path"]: e for e in store.load(job).entries}


def decisions(store, job):
    return {d.subjects[0]: d for d in store.load(job).decisions}


def waiting(store, job):
    return pending(store, job)["decisions"]


# -- code -----------------------------------------------------------------------------------------

def test_code_decides_a_header_row_that_reads_as_a_mapping(store, root):
    b.workbook(root / "fields.xlsx", {"Notes": [["x"]], "Fields": b.MAPPING_ROWS})
    job = scanned(store, root)
    run(store, job)
    entry = entries(store, job)["fields.xlsx"]
    assert (entry["state"], entry["handler"], entry["decided_by"]) == ("claimed", "mapping", "code")
    decision = decisions(store, job)["fields.xlsx"]
    assert (decision.kind, decision.actor, decision.choice) == ("handler", "code", "mapping")
    assert "Source Field" in decision.steps[-1]["why"]


@pytest.mark.parametrize("header", [
    ["Source Column", "Destination Column"],
    ["Source_Attribute", "Target Element"],
    ["Source Field Name", "Destination Field Name", "Transformation"],
    ["Field", "Type", "Mapping"],
    ["Attribute", "JSON Mapping"],
])
def test_each_mapping_header_shape_is_read_by_code(store, root, header):
    b.workbook(root / "a.xlsx", {"A": [["An invented title"], [], header, ["1", "2", "3"]]})
    job = scanned(store, root)
    run(store, job)
    assert entries(store, job)["a.xlsx"]["decided_by"] == "code"


def test_a_mapping_that_names_secret_fields_is_still_settled_by_code(store, root):
    b.write(root / "a.csv", "Source Field,Target Field\nPassword,Access Token\n")
    job = scanned(store, root)
    run(store, job)
    assert entries(store, job)["a.csv"]["handler"] == "mapping"
    assert person_queue(store, job)["count"] == 0


@pytest.mark.parametrize("rows", [
    [["Interface", "Source", "Target", "Frequency"]],
    [["Test ID", "Field", "Mapping Status", "Result"]],
    [["Field", "Type", "Client Mapping Comments"]],
    [["Source Value", "Destination Value"]],
    [["Source Name", "Target Name"]],
    [["Gadget", "Cog"], ["Source Field", "Target Field"]],
    [["An invented title"], ["Gadget", "Cog"], ["Field", "Mapping"]],
])
def test_a_header_row_that_is_not_plainly_a_mapping_goes_to_jev(store, root, rows):
    b.workbook(root / "a.xlsx", {"A": rows})
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: ("table", 0.99)))
    assert entries(store, job)["a.xlsx"]["decided_by"] == "jev"


def test_certain_claims_pins_and_unhandled_files_already_name_their_actor(store, root):
    b.write(root / "a.md", "# a")
    b.write(root / "b.log", "words")
    b.write(root / "c.one", b.ONENOTE)
    b.write(root / "hive-ingest-routing.toml", '[[pin]]\npath = "b.log"\nhandler = "document"\n')
    ledger = entries(store, scanned(store, root))
    assert {p: e["decided_by"] for p, e in ledger.items()} == {
        "a.md": "code", "b.log": "pin", "c.one": "code", "hive-ingest-routing.toml": "code"}


# -- Jev ------------------------------------------------------------------------------------------

def test_jev_decides_when_it_is_sure_and_the_ledger_keeps_its_question(store, root):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scanned(store, root)
    jev = b.FakeJev(lambda state: ("table", 0.97))
    summary = run(store, job, jev)
    entry = entries(store, job)["plan.xlsx"]
    assert (entry["handler"], entry["decided_by"]) == ("table", "jev")
    step = decisions(store, job)["plan.xlsx"].steps[-1]
    assert step["actor"] == "jev" and step["model"] == VALIDATED_MODEL_ID
    assert step["question"]["type"] == "choice"
    assert set(step["question"]["criteria"]) == {"mapping", "table", "none"}
    assert step["answer"] == "table" and step["probabilities"]["table"] == 0.97
    state, _ = jev.asked[0]
    assert state["path"] == "plan.xlsx" and "Colour" in json.dumps(state)
    assert summary["decided_by"] == {
        "code": 0, "pin": 0, "jev": 1, "claude": 0, "person": 0, "nobody": 0}


@pytest.mark.parametrize(("claude", "kinds"), [("table", {}), ("mapping", {"disagreement": 1})])
def test_between_the_floors_claude_decides_and_a_difference_goes_to_a_person(
        store, root, claude, kinds):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: ("table", 0.7)))
    assert entries(store, job)["plan.xlsx"]["state"] == "ambiguous"
    (item,) = waiting(store, job)
    answer(store, job, [{"id": item["id"], "choice": claude, "reason": "read the rows"}])
    queue = person_queue(store, job)
    assert queue["kinds"] == {**dict.fromkeys(PERSON_KINDS, 0), **kinds}
    entry = entries(store, job)["plan.xlsx"]
    if kinds:
        assert (entry["state"], entry["decided_by"]) == ("ambiguous", None)
    else:
        assert (entry["handler"], entry["decided_by"]) == ("table", "claude")


def test_below_the_lower_floor_jev_takes_no_side_so_claude_settles_alone(store, root):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: ("table", 0.5)))
    (item,) = waiting(store, job)
    answer(store, job, [{"id": item["id"], "choice": "mapping", "reason": "read the rows"}])
    assert entries(store, job)["plan.xlsx"]["decided_by"] == "claude"
    assert person_queue(store, job)["count"] == 0


def test_claude_is_not_shown_what_jev_answered(store, root):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: ("table", 0.7)))
    (item,) = waiting(store, job)
    assert set(item) == {"id", "kind", "files", "files_not_listed", "path", "options",
                         "why", "excerpt"}
    assert "0.7" not in json.dumps(item) and item["why"] == "Jev was not sure"
    assert item["path"] == str(root / "plan.xlsx") and "Colour" in json.dumps(item["excerpt"])


def test_a_transient_jev_error_goes_to_claude_and_says_why(store, root):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scanned(store, root)
    summary = run(store, job, b.FakeJev(lambda state: SystemOneTransient("429")))
    (item,) = waiting(store, job)
    assert "429" in item["why"] and "transient" in item["why"]
    assert decisions(store, job)["plan.xlsx"].steps[-1]["actor"] == "jev"
    assert summary["run"]["jev_transient_errors"] == 1


@pytest.mark.parametrize("response", [
    {}, {"answers": {}},
    {"answers": {"handler": {"type": "choice", "choice": "table",
                             "probabilities": {"table": 1.0}, "confidence": 1.0}}},
])
def test_a_malformed_jev_answer_goes_to_claude(store, root, response):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: response))
    (item,) = waiting(store, job)
    assert "no usable answer" in item["why"]


def test_a_permanent_jev_error_stops_the_run_and_keeps_what_was_decided(store, root):
    b.workbook(root / "a.xlsx", {"A": b.UNCLEAR_ROWS})
    b.workbook(root / "b.xlsx", {"B": b.SCRIPT_ROWS})
    job = scanned(store, root)

    def refuse_b(state):
        return SystemOnePermanent("401: bad key") if state["path"] == "b.xlsx" else ("table", 0.99)

    with pytest.raises(LadderStopped) as stop:
        run(store, job, b.FakeJev(refuse_b))
    assert "401" in str(stop.value) and "b.xlsx" in str(stop.value)
    assert entries(store, job)["a.xlsx"]["decided_by"] == "jev"
    again = b.FakeJev(lambda state: ("table", 0.99))
    run(store, job, again)
    assert [state["path"] for state, _ in again.asked] == ["b.xlsx"]


def test_jev_choosing_no_handler_makes_an_unhandled_file_for_the_person(store, root):
    b.workbook(root / "odd.xlsx", {"A": b.UNCLEAR_ROWS})
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: ("none", 0.99)))
    entry = entries(store, job)["odd.xlsx"]
    assert (entry["state"], entry["handler"], entry["decided_by"]) == (
        "unhandled", "catch-all", "jev")
    assert person_queue(store, job)["kinds"]["unhandled-file"] == 1


def test_claude_choosing_no_handler_makes_an_unhandled_file_for_the_person(store, root):
    b.write(root / "trace.log", "line\n")
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: ("document", 0.5)))
    (item,) = waiting(store, job)
    assert set(item["options"]) == {"document", "none"}
    answer(store, job, [{"id": item["id"], "choice": "none", "reason": "a log, not prose"}])
    assert entries(store, job)["trace.log"]["decided_by"] == "claude"
    assert person_queue(store, job)["kinds"]["unhandled-file"] == 1


def test_identical_files_are_one_question_and_one_answer_for_both(store, root):
    b.write(root / "a.csv", "Gadget,Cog\n1,2\n")
    b.write(root / "copy" / "a.csv", "Gadget,Cog\n1,2\n")
    job = scanned(store, root)
    jev = b.FakeJev(lambda state: ("table", 0.99))
    run(store, job, jev)
    assert len(jev.asked) == 1
    assert [e["decided_by"] for e in entries(store, job).values()] == ["jev", "jev"]


@pytest.mark.parametrize("edited", ["a.csv", "copy/a.csv"])
def test_an_identical_file_that_changed_is_its_own_failed_check(store, root, edited):
    b.write(root / "a.csv", "Gadget,Cog\n1,2\n")
    b.write(root / "copy" / "a.csv", "Gadget,Cog\n1,2\n")
    job = scanned(store, root)
    (root / edited).write_text("Gadget,Cog\n3,4\n")
    run(store, job, b.FakeJev(lambda state: ("table", 0.99)))
    (item,) = person_queue(store, job)["items"]
    assert (item["kind"], item["files"]) == ("failed-check", [edited])
    ledger = entries(store, job)
    assert ledger.pop(edited)["state"] == "ambiguous"
    assert [e["decided_by"] for e in ledger.values()] == ["jev"]


def test_a_copy_named_like_keys_holds_back_the_whole_question(store, root):
    b.write(root / "a.csv", "Gadget,Cog\n1,2\n")
    path = b.write(root / "passwords.csv", "Gadget,Cog\n1,2\n")
    job = scanned(store, root)
    path.chmod(0)
    run(store, job)
    assert waiting(store, job) == []
    (item,) = person_queue(store, job)["items"]
    assert (item["kind"], item["files"]) == ("unhandled-file", ["a.csv", "passwords.csv"])
    assert "credentials" in item["why"]


def test_a_changed_copy_of_a_file_named_like_keys_is_its_own_failed_check(store, root):
    plain = b.write(root / "a.csv", "Gadget,Cog\n1,2\n")
    keys = b.write(root / "passwords.csv", "Gadget,Cog\n1,2\n")
    job = scanned(store, root)
    plain.write_text("Gadget,Cog\n3,4\n")
    keys.chmod(0)
    run(store, job)
    assert waiting(store, job) == []
    items = {i["kind"]: i for i in person_queue(store, job)["items"]}
    assert items["failed-check"]["files"] == ["a.csv"]
    assert items["unhandled-file"]["files"] == ["passwords.csv"]
    assert "credentials" in items["unhandled-file"]["why"]


def test_a_probable_claim_of_a_handler_the_ladder_cannot_describe_is_named(store, root):
    class Gizmo(FormatHandler):
        name = "gizmo"
        probable = frozenset({"csv"})

    b.write(root / "a.csv", "Gadget,Cog\n1,2\n")
    job = scan_folder(root, store, registry=Registry([Gizmo()]))["job"]
    with pytest.raises(LadderBug, match="gizmo"):
        run(store, job)


def test_a_second_run_asks_nothing_again_and_adds_nothing(store, root):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    b.write(root / "c.one", b.ONENOTE)
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: ("table", 0.5)))
    before = [d.id for d in store.load(job).decisions]
    run(store, job)
    assert [d.id for d in store.load(job).decisions] == before


def test_the_ledger_file_itself_names_the_actor(store, root):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: ("table", 0.99)))
    (line,) = (store.directory / job / "ledger.jsonl").read_text().splitlines()
    assert json.loads(line)["decided_by"] == "jev"


# -- what never reaches a model -----------------------------------------------------------------

@pytest.mark.parametrize("name", [
    "passwords.csv", "api_keys.csv", "secrets/list.csv", "Prod Credentials.csv", "token.csv"])
def test_a_file_named_like_keys_is_not_opened_and_not_sent(store, root, name):
    path = b.write(root / name, "a,b\n1,2\n")
    job = scanned(store, root)
    # Opening it now would fail, and the run would report that failure instead.
    path.chmod(0)
    run(store, job)
    assert waiting(store, job) == []
    (item,) = person_queue(store, job)["items"]
    assert item["kind"] == "unhandled-file" and "credentials" in item["why"]
    assert decisions(store, job)[name].excerpt is None


@pytest.mark.parametrize("rows", [
    [["Setting", "Value"], ["Password", "invented-value"]],
    [["Setting", "Value"], ["url", "https://user:invented@example.invalid/x"]],
    [["Setting", "Value"], ["auth", "password=invented-value"]],
    [["Setting", "Value"], ["auth", "Bearer inv3nted0000000000000"]],
    [["Setting", "Value"], ["key", "-----BEGIN RSA PRIVATE KEY-----"]],
])
def test_rows_that_look_like_credentials_go_to_a_person_and_to_no_model(store, root, rows):
    b.workbook(root / "env.xlsx", {"Gadgets": b.UNCLEAR_ROWS, "Hidden": rows})
    job = scanned(store, root)
    summary = run(store, job)
    assert waiting(store, job) == []
    queue = person_queue(store, job)
    (item,) = queue["items"]
    assert item["kind"] == "unhandled-file" and "credentials" in item["why"]
    assert set(item["options"]) == {"exclude", "needs-handler"}
    entry = entries(store, job)["env.xlsx"]
    assert (entry["state"], entry["decided_by"]) == ("unhandled", "code")
    assert "credentials" in entry["reason"]
    told = json.dumps([summary, queue, pending(store, job), coverage(store, job)])
    kept = Path(item["draft"]).read_text() + (store.directory / job / "decisions.jsonl").read_text()
    for text in (told, kept):
        assert "invented" not in text and "inv3nted" not in text and "PRIVATE KEY" not in text


def test_a_postman_environment_never_reaches_the_ladder(store, root):
    b.write(root / "env.json", json.dumps({"_postman_variable_scope": "environment",
                                           "values": [{"key": "k", "value": "invented"}]}))
    job = scanned(store, root)
    summary = run(store, job)
    entry = entries(store, job)["env.json"]
    assert (entry["state"], entry["handler"]) == ("claimed", "api")
    assert store.load(job).decisions == []
    assert "invented" not in json.dumps([summary, waiting(store, job), person_queue(store, job)])


def test_a_format_code_reads_no_excerpt_of_still_waits_for_claude(store, root):
    b.excel(root / "old.xls", None)
    job = scanned(store, root)
    run(store, job)
    (item,) = waiting(store, job)
    assert "no excerpt" in item["why"] and item["excerpt"] is None


def test_excluded_files_are_never_part_of_a_question(store, root):
    b.write(root / "hive-ingest-routing.toml", "")
    job = scanned(store, root)
    run(store, job)
    assert store.load(job).decisions == []


# -- checks and unreadable files ---------------------------------------------------------------

def test_a_file_that_changed_since_the_scan_is_a_failed_check(store, root):
    path = b.write(root / "a.csv", "Gadget,Cog\n1,2\n")
    job = scanned(store, root)
    path.write_text("Gadget,Cog\n3,4\n")
    run(store, job)
    (item,) = person_queue(store, job)["items"]
    assert item["kind"] == "failed-check" and set(item["options"]) == {"exclude", "rescan"}
    assert entries(store, job)["a.csv"]["state"] == "ambiguous"
    settle(store, job, item["id"], "rescan", "saved while scanning")
    assert coverage(store, job)["ladder"]["person_queue"]["count"] == 0


def test_a_file_that_is_gone_or_now_a_link_is_a_failed_check(store, root):
    first = b.write(root / "a.csv", "a,b\n")
    second = b.write(root / "b.csv", "c,d\n")
    job = scanned(store, root)
    first.unlink()
    second.unlink()
    os.symlink("/etc/hostname", second)
    run(store, job)
    assert person_queue(store, job)["kinds"]["failed-check"] == 2


def test_a_workbook_code_cannot_read_is_an_unhandled_file(store, root):
    b.office(root / "broken.xlsx", "xlsx")
    job = scanned(store, root)
    run(store, job)
    entry = entries(store, job)["broken.xlsx"]
    assert (entry["state"], entry["decided_by"]) == ("unhandled", "code")
    assert "cannot read" in entry["reason"]
    assert person_queue(store, job)["kinds"]["unhandled-file"] == 1


# -- Claude ---------------------------------------------------------------------------------------

def test_answers_are_checked_as_a_whole_before_any_is_applied(store, root):
    b.workbook(root / "a.xlsx", {"A": b.UNCLEAR_ROWS})
    b.workbook(root / "b.xlsx", {"B": b.SCRIPT_ROWS})
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: ("table", 0.5)))
    first, second = waiting(store, job)
    good = {"id": first["id"], "choice": "table", "reason": "rows"}
    for bad, word in (
        ({"id": second["id"], "choice": "diagram", "reason": "r"}, "diagram"),
        ({"id": second["id"], "choice": "table", "reason": " "}, "reason"),
        ({"id": "nope", "choice": "table", "reason": "r"}, "nope"),
        (good, "twice"),
    ):
        with pytest.raises(LadderError, match=word):
            answer(store, job, [good, bad])
    assert len(waiting(store, job)) == 2
    assert answer(store, job, [good])["waiting_for_claude"] == 1
    with pytest.raises(LadderError, match="not waiting"):
        answer(store, job, [good])


def test_the_pending_list_stays_short(store, root):
    for n in range(8):
        b.write(root / f"{n}.csv", f"Gadget,Cog\n{n},2\n")
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: ("table", 0.5)))
    report = pending(store, job, limit=3)
    assert (report["count"], len(report["decisions"]), report["not_listed"]) == (8, 3, 5)


# -- the person queue ---------------------------------------------------------------------------

def test_every_unhandled_file_is_a_draft_note_for_the_person(store, root):
    b.write(root / "c.one", b.ONENOTE)
    job = scanned(store, root)
    run(store, job)
    (item,) = person_queue(store, job)["items"]
    assert (item["kind"], item["files"]) == ("unhandled-file", ["c.one"])
    note = memory_to_record(Path(item["draft"]).read_text(encoding="utf-8"))
    assert note["status"] == "draft" and "c.one" in note["memory"]
    assert "exclude" in note["memory"] and "needs-handler" in note["memory"]
    assert note["title"] and note["context"]


def test_a_disagreement_draft_names_both_answers(store, root):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda state: ("table", 0.7)))
    (item,) = waiting(store, job)
    answer(store, job, [{"id": item["id"], "choice": "mapping", "reason": "column pairs"}])
    (queued,) = person_queue(store, job)["items"]
    note = memory_to_record(Path(queued["draft"]).read_text(encoding="utf-8"))
    assert "Jev: table (probability 0.70)" in note["memory"]
    assert "Claude: mapping" in note["memory"] and "column pairs" in note["memory"]


@pytest.mark.parametrize(("choice", "state", "handler"), [
    ("mapping", "claimed", "mapping"),
    ("exclude", "excluded", None),
    ("needs-handler", "unhandled", "catch-all"),
])
def test_the_person_settles_a_disagreement(store, root, choice, state, handler):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scanned(store, root)
    run(store, job, b.FakeJev(lambda s: ("table", 0.7)))
    (item,) = waiting(store, job)
    answer(store, job, [{"id": item["id"], "choice": "mapping", "reason": "r"}])
    settle(store, job, item["id"], choice, "I opened it")
    entry = entries(store, job)["plan.xlsx"]
    assert (entry["state"], entry["handler"], entry["decided_by"]) == (state, handler, "person")
    assert person_queue(store, job)["count"] == 0
    assert coverage(store, job)["decided_by"]["person"] == 1


def test_the_person_excludes_an_unhandled_file_with_a_reason(store, root):
    b.write(root / "c.one", b.ONENOTE)
    job = scanned(store, root)
    run(store, job)
    (item,) = person_queue(store, job)["items"]
    with pytest.raises(LadderError, match="reason"):
        settle(store, job, item["id"], "exclude", "")
    with pytest.raises(LadderError, match="table"):
        settle(store, job, item["id"], "table", "r")
    settle(store, job, item["id"], "exclude", "private notebook")
    assert not Path(item["draft"]).exists()
    entry = entries(store, job)["c.one"]
    assert entry["state"] == "excluded" and "private notebook" in entry["reason"]


def test_a_failed_check_and_a_card_override_reach_the_person_as_drafts(store, root):
    b.write(root / "a.md", "# a")
    job = scanned(store, root)
    report_failed_check(store, job, "a.md", "citation resolves", ["the id is unknown"])
    report_card_override(
        store, job, card="widget/calibration", product="widget",
        correction="The tolerance is 0.25 units.", rationale="The new record says so.",
        evidence=["a.md"])
    items = {i["kind"]: i for i in person_queue(store, job)["items"]}
    check = memory_to_record(Path(items["failed-check"]["draft"]).read_text(encoding="utf-8"))
    assert "citation resolves" in check["memory"] and check["status"] == "draft"
    override = correction_to_record(
        Path(items["card-override"]["draft"]).read_text(encoding="utf-8"))
    assert (override["corrects"], override["status"]) == ("widget/calibration", "draft")
    assert override["correction"] == "The tolerance is 0.25 units."
    settle(store, job, items["card-override"]["id"], "accept", "checked")
    assert not Path(items["card-override"]["draft"]).exists()
    assert Path(items["failed-check"]["draft"]).exists()
    assert coverage(store, job)["ladder"]["person_queue"]["count"] == 1


def test_only_the_four_kinds_can_reach_a_person():
    assert PERSON_KINDS == ("disagreement", "failed-check", "card-override", "unhandled-file")
    decision = Decision.new("d-0001", "handler", ["a"], {"table": "t"})
    with pytest.raises(LadderBug, match="low-confidence"):
        decision.to_person("low-confidence", ["exclude"], "no")


def test_a_stored_item_of_any_other_kind_fails_the_gate(store, root):
    b.write(root / "c.one", b.ONENOTE)
    job = scanned(store, root)
    run(store, job)
    path = store.directory / job / "decisions.jsonl"
    record = json.loads(path.read_text().splitlines()[-1])
    record["person_kind"] = "jev-unsure"
    path.write_text(json.dumps(record) + "\n")
    with pytest.raises(LadderBug, match="jev-unsure"):
        coverage(store, job)


@pytest.mark.parametrize(("act", "lean"), [(0.5, 0.6), (1.2, 0.5), (0.9, -0.1)])
def test_floors_that_make_no_sense_are_refused(act, lean):
    with pytest.raises(LadderError, match="floor"):
        Thresholds(act=act, lean=lean)


def test_a_workbook_that_opens_with_the_default_password_is_read(store, root, tmp_path):
    plain = b.workbook(tmp_path / "plain.xlsx", {"Fields": b.MAPPING_ROWS})
    with zipfile.ZipFile(plain, "a") as package:
        package.writestr("padding.bin", bytes(5000))
    root.mkdir()
    with plain.open("rb") as source, (root / "locked.xlsx").open("wb") as target:
        OOXMLFile(source).encrypt("VelvetSweatshop", target)
    job = scanned(store, root)
    run(store, job)
    assert entries(store, job)["locked.xlsx"]["handler"] == "mapping"


def test_a_large_workbook_sends_a_bounded_question(store, root):
    sheets = {f"Sheet {n}": [[f"heading {n} {m} " * 8 for m in range(40)]] * 60
              for n in range(30)}
    b.workbook(root / "big.xlsx", sheets)
    job = scanned(store, root)
    jev = b.FakeJev(lambda state: ("table", 0.5))
    run(store, job, jev)
    state, _ = jev.asked[0]
    assert json_bytes(state) <= STATE_BYTES
    (item,) = waiting(store, job)
    assert json_bytes(item["excerpt"]) <= EXCERPT_BYTES


def test_a_draft_reads_as_a_sentence(store, root):
    b.write(root / "c.one", b.ONENOTE)
    job = scanned(store, root)
    run(store, job)
    (item,) = person_queue(store, job)["items"]
    note = memory_to_record(Path(item["draft"]).read_text(encoding="utf-8"))
    assert note["description"].startswith("No handler claims")
    assert note["memory"].startswith("No handler claims")
