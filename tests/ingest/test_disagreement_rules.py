"""Standing disagreement rules: each rule settles automatically, and records which rule settled
it and why. Every fixture here is synthetic; Docling and Jev are fakes."""
import json
from pathlib import Path

import pytest

from hive.ingest import queues
from hive.ingest.cli import main
from hive.ingest.diagram.extract import extract_diagrams, list_diagram_elements
from hive.ingest.diagram.publish import current
from hive.ingest.diagram.resolve import SECRET_WHY, picture_counts
from hive.ingest.diagram.transcribe import (
    TranscriptionError,
    pending_pictures,
    transcribe_pictures,
)
from hive.ingest.docling import DoclingReader, DoclingServe, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.extraction import list_elements
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import (
    PERSON_KINDS,
    RULE_BLOAT_JEV_KEEP,
    RULE_BLOAT_JEV_REMOVE,
    RULE_EDGE_DOUBTED,
    RULE_PICTURE_CHECK_SECOND_LOOK,
    RULE_PICTURE_CLAUDE_WINS,
    RULE_TEXT_JEV_DOUBT,
    RULE_WITHHELD_EDGE,
    RULE_WITHHELD_PICTURE,
    STANDING_RULES,
    LadderBug,
    LadderError,
    Thresholds,
)
from hive.ingest.routing import decide
from hive.ingest.rules import apply_standing_rules
from hive.ingest.scan import scan_folder
from hive.ingest.summary import LIST_LIMIT, coverage
from tests.ingest import builders as b
from tests.ingest import slidebuild as sl
from tests.ingest.fake_docling import FakeServe, serving
from tests.ingest.test_bloat import FLOORS as BLOAT_FLOORS
from tests.ingest.test_bloat import SIGN_OFF, Nouls, removed, single, text_of
from tests.ingest.test_diagrams import (
    FLOW,
    SCREEN,
    World,
    claims,
    flow_transcription,
    judge,
    legacy_disagreement,
    never_jev,
    picture_record,
    records,
    says,
    the_picture,
    transcribed,
)

FLOORS = Thresholds(act=0.9, lean=0.6)


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


@pytest.fixture
def root(tmp_path):
    return tmp_path / "folder"


@pytest.fixture
def world():
    return World()


@pytest.fixture
def fake(world):
    with serving(FakeServe(world, pending_polls=0)) as server:
        yield server


def reader(server) -> DoclingReader:
    return DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None))


def run_diagrams(store, root, fake) -> str:
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader(fake), namespace="acme")
    extract_diagrams(store, job)
    return job


def diagram_ledger(store, job) -> list[dict]:
    return list_diagram_elements(store, job, limit=100)["elements"]


def stored_decisions(store, job) -> list[dict]:
    lines = (store.directory / job / "decisions.jsonl").read_text(encoding="ascii").splitlines()
    latest = {}
    for line in lines:
        item = json.loads(line)
        latest[item["id"]] = item
    return list(latest.values())


def legacy_pending_bloat(store, job):
    """Put a bloat decision back into the pre-gap-3 waiting-claude state (Jev leaned) so
    the standing disagreement rules and apply-rules can be tested on legacy jobs."""
    for decision in store.load(job).decisions:
        if decision.kind == "bloat":
            decision.steps = [s for s in decision.steps if s["outcome"] != "settled"]
            decision.status, decision.actor, decision.choice = "waiting-claude", None, None
            decision.why, decision.rule, decision.escalation = "", "", "Jev was not sure"
            store.save_decision(job, decision)


# -- Rule 1: bloat disagreement (Jev remove, Claude keep) -> keep ---------------------------------

def test_rule_bloat_jev_remove_claude_keep_settles_keep(store, tmp_path):
    job = single(store, tmp_path, SIGN_OFF)
    decide(store, job, Nouls(lambda _: 0.25), thresholds=BLOAT_FLOORS)
    legacy_pending_bloat(store, job)
    (waiting,) = queues.pending(store, job)["decisions"]
    reply = queues.answer(store, job, [
        {"id": waiting["id"], "choice": "keep", "reason": "it carries a design rule"}])
    assert reply["decided"] == 1 and reply["sent_to_person"] == 0
    assert queues.person_queue(store, job)["count"] == 0
    assert SIGN_OFF in text_of(store, job) and removed(store, job) == []
    (decision,) = store.load(job).decisions
    assert (decision.status, decision.actor, decision.choice, decision.rule) == (
        "decided", "code", "keep", RULE_BLOAT_JEV_REMOVE)
    assert decision.steps[-1]["outcome"] == "settled"
    assert decision.steps[-1]["rule"] == RULE_BLOAT_JEV_REMOVE
    settled = coverage(store, job)["ladder"]["settled_by_rule"]
    assert settled["count"] == 1 and settled["rules"][RULE_BLOAT_JEV_REMOVE] == 1


# -- Rule 7: bloat disagreement (Jev keep, Claude remove) -> keep ---------------------------------

def test_rule_bloat_jev_keep_claude_remove_settles_keep(store, tmp_path):
    job = single(store, tmp_path, SIGN_OFF)
    decide(store, job, Nouls(lambda _: 0.75), thresholds=BLOAT_FLOORS)
    legacy_pending_bloat(store, job)
    (waiting,) = queues.pending(store, job)["decisions"]
    reply = queues.answer(store, job, [
        {"id": waiting["id"], "choice": "remove", "reason": "looks like a form"}])
    assert reply["decided"] == 1 and reply["sent_to_person"] == 0
    assert queues.person_queue(store, job)["count"] == 0
    assert SIGN_OFF in text_of(store, job) and removed(store, job) == []
    (decision,) = store.load(job).decisions
    assert (decision.status, decision.actor, decision.choice, decision.rule) == (
        "decided", "code", "keep", RULE_BLOAT_JEV_KEEP)
    assert "Jev leaned keep" in decision.why and "looks like a form" in decision.why
    settled = coverage(store, job)["ladder"]["settled_by_rule"]
    assert settled["count"] == 1 and settled["rules"][RULE_BLOAT_JEV_KEEP] == 1


# -- Rule 2: edge disagreement (Jev wrong, Claude holds) -> keep, marked doubted by Jev -----------

def test_rule_transcribed_edge_jev_wrong_claude_holds_marks_doubted(store, root, fake, world):
    job, _ = transcribed(store, root, fake, world)
    summary = decide(store, job, claims("wrong"))
    assert queues.person_queue(store, job)["count"] == 0
    record = picture_record(store, job)
    (edge,) = record["edges"]
    assert (edge["review"]["state"], edge["review"]["actor"], edge["review"]["rule"]) == (
        "confirmed", "code", RULE_EDGE_DOUBTED)
    assert edge["review"]["doubted_by_jev"] is True
    assert "doubted by Jev" in edge["review"]["why"]
    assert record["mermaid"].count("-->") == 1
    assert summary["ladder"]["settled_by_rule"]["rules"][RULE_EDGE_DOUBTED] == 1
    assert summary["run"]["jev_asked"] == 3


def test_rule_geometric_edge_jev_wrong_claude_holds_marks_doubted(store, root, fake):
    sl.deck(root / "Widget Interfaces v1.0.pptx", [sl.interfaces()])
    job = run_diagrams(store, root, fake)
    decide(store, job, b.BatchJev(
        lambda q, state: ("wrong" if "Planner -> Broker" in q["instructions"] else "silent", 0.9)))
    waiting = queues.pending(store, job, 10)["decisions"]
    reply = queues.answer(store, job, [
        {"id": d["id"], "choice": "holds", "reason": "arrow shown on the slide"}
        for d in waiting])
    assert reply["sent_to_person"] == 0 and queues.person_queue(store, job)["count"] == 0
    record = records(store, job)["acme/diagram/widget-interfaces@v1.0"]
    first = record["edges"][0]["review"]
    assert (first["state"], first["actor"], first["rule"], first["doubted_by_jev"]) == (
        "confirmed", "code", RULE_EDGE_DOUBTED, True)
    assert "doubted by Jev" in first["why"]
    assert record["mermaid"].count("-->") == 4
    assert coverage(store, job)["ladder"]["settled_by_rule"]["rules"][RULE_EDGE_DOUBTED] == 1


# -- Rule 3: edge question withheld as credential-like -> wrong ("not verified") ------------------

def test_rule_withheld_edge_settles_wrong_not_verified(store, root, fake):
    sl.deck(root / "Widget Interfaces v1.0.pptx", [
        sl.interfaces() + sl.text(30, (5, 72, 60, 3), "password = Zx81-hunter22")])
    job = run_diagrams(store, root, fake)
    summary = decide(store, job, never_jev)
    assert queues.pending(store, job, 10)["count"] == 0
    assert queues.person_queue(store, job)["count"] == 0
    assert summary["ladder"]["settled_by_rule"]["rules"][RULE_WITHHELD_EDGE] == 4
    record = records(store, job)["acme/diagram/widget-interfaces@v1.0"]
    assert all(
        (e["review"]["state"], e["review"]["actor"], e["review"]["why"], e["review"]["rule"])
        == ("rejected", "code", "not verified", RULE_WITHHELD_EDGE)
        for e in record["edges"])
    assert "-->" not in record["mermaid"]
    left_out = [e for e in diagram_ledger(store, job) if e["state"] == "left out"
                and e["kind"] == "shape"]
    assert len(left_out) == 4
    assert all(e["rule"] == RULE_WITHHELD_EDGE and "not verified" in e["reason"]
               for e in left_out)
    assert "hunter22" not in json.dumps(stored_decisions(store, job))


# -- Rule 4: failed picture check -> second fresh Claude look -------------------------------------

def test_rule_failed_picture_check_accepted_only_when_every_flagged_label_confirmed(
        store, root, fake, world):
    job, _ = transcribed(store, root, fake, world, nodes=[
        {"id": "a", "label": "Billing Engine"}, {"id": "b", "label": "Invoice Queue"}])
    assert queues.person_queue(store, job)["count"] == 0
    (waiting,) = queues.pending(store, job)["decisions"]
    assert waiting["kind"] == "check"
    assert Path(waiting["path"]).read_bytes() == FLOW
    assert waiting["excerpt"] == {"flagged_labels": ["Billing Engine", "Invoice Queue"],
                                  "flagged_labels_not_listed": 0}
    # Jev is not asked before the second look settles the labels.
    decide(store, job, never_jev)
    assert records(store, job) == {}
    reply = queues.answer(store, job, [{
        "id": waiting["id"], "choice": "confirm",
        "confirmed": ["Billing Engine", "Invoice Queue"],
        "reason": "fresh look shows both boxes verbatim"}])
    assert reply["decided"] == 1 and reply["sent_to_person"] == 0
    assert reply["next"] == "decide"
    assert reply["settled_by_rule"]["rules"][RULE_PICTURE_CHECK_SECOND_LOOK] == 1
    assert queues.person_queue(store, job)["count"] == 0
    decide(store, job, says("holds"))
    record = picture_record(store, job)
    assert (record["review"]["state"], record["review"]["actor"], record["review"]["rule"]) == (
        "confirmed", "code", RULE_PICTURE_CHECK_SECOND_LOOK)
    (pic_entry,) = [e for e in diagram_ledger(store, job) if e["kind"] == "picture"]
    assert pic_entry["rule"] == RULE_PICTURE_CHECK_SECOND_LOOK


@pytest.mark.parametrize(("choice", "confirmed"), [
    ("confirm", ["Billing Engine"]),
    ("unconfirmed", ["Billing Engine"]),
    ("unconfirmed", None),
])
def test_rule_failed_picture_check_stays_open_when_second_look_misses_any_label(
        store, root, fake, world, choice, confirmed):
    job, _ = transcribed(store, root, fake, world, nodes=[
        {"id": "a", "label": "Billing Engine"}, {"id": "b", "label": "Invoice Queue"}])
    (waiting,) = queues.pending(store, job)["decisions"]
    payload = {"id": waiting["id"], "choice": choice, "reason": "Invoice Queue is cut off"}
    if confirmed is not None:
        payload["confirmed"] = confirmed
    reply = queues.answer(store, job, [payload])
    assert reply["sent_to_person"] == 1 and reply["decided"] == 0
    assert reply["settled_by_rule"]["count"] == 0
    (item,) = queues.person_queue(store, job)["items"]
    assert (item["kind"], item["options"]) == ("failed-check", ["accept", "reject"])
    if confirmed is not None:
        assert "confirmed 1 of 2 flagged labels" in item["why"]
    assert records(store, job) == {}


def test_withheld_failed_picture_check_gets_no_second_look_and_stays_in_person_queue(
        store, root, fake, world):
    job, _ = transcribed(store, root, fake, world,
                         edges=[{"from": "a", "to": "b", "label": "Password=Zx81hunter22"}])
    assert queues.pending(store, job)["count"] == 0
    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "failed-check" and "withheld" in item["why"]
    assert "hunter22" not in item["why"]


# -- Rule 5: picture decoration/content disagreement -> takes Claude's answer ---------------------

def test_rule_picture_disagreement_claude_decoration_wins(store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    job = run_diagrams(store, root, fake)
    decide(store, job, judge("content"))
    transcribe_pictures(store, job, reader(fake), [
        {"id": the_picture(store, job), "kind": "decoration", "reason": "pure banner"}])
    assert queues.person_queue(store, job)["count"] == 0
    figures = [e for e in list_elements(store, job, "acme/doc/widget-design@v1.0")["elements"]
               if e["kind"] == "figure"]
    assert (figures[0]["state"], figures[0]["actor"]) == ("left out", "code")
    (pic_entry,) = [e for e in diagram_ledger(store, job) if e["kind"] == "picture"]
    assert pic_entry["rule"] == RULE_PICTURE_CLAUDE_WINS
    settled = coverage(store, job)["ladder"]["settled_by_rule"]
    assert settled["rules"][RULE_PICTURE_CLAUDE_WINS] == 1


def test_rule_picture_disagreement_claude_content_wins(store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    job = run_diagrams(store, root, fake)
    # Jev leans decoration (0.85, between lean 0.80 and act 0.93), so picture waits for Claude.
    decide(store, job, b.BatchJev(lambda q, s: ("decoration", 0.85)))
    transcribe_pictures(store, job, reader(fake), [flow_transcription(the_picture(store, job))])
    assert queues.person_queue(store, job)["count"] == 0
    settled = coverage(store, job)["ladder"]["settled_by_rule"]
    assert settled["rules"][RULE_PICTURE_CLAUDE_WINS] == 1
    decide(store, job, says("holds"))
    assert len(records(store, job)) == 1


# -- Rule 6: Jev doubt on a transcribed text -> keeps text as read --------------------------------

@pytest.mark.parametrize("given", [
    {"kind": "table", "reason": "a grid", "rows": [["Widget screen"], ["Save"]]},
    {"kind": "screenshot", "reason": "a dialog", "labels": ["Widget screen", "Save"]},
])
def test_rule_text_jev_doubt_keeps_transcribed_text_as_read(store, root, fake, world, given):
    world.word(root / "Widget Design v1.0.docx", {"rId1": SCREEN})
    job = run_diagrams(store, root, fake)
    decide(store, job, judge("content"))
    transcribe_pictures(store, job, reader(fake), [{"id": the_picture(store, job), **given}])
    summary = decide(store, job, b.BatchJev(
        lambda q, state: ("wrong" if "'Save'" in q["instructions"] else "holds", 0.97)))
    assert queues.person_queue(store, job)["count"] == 0
    assert summary["ladder"]["settled_by_rule"]["rules"][RULE_TEXT_JEV_DOUBT] == 1
    record = picture_record(store, job)
    items = record["rows"] if given["kind"] == "table" else record["labels"]
    save_review = items[1]["review"]
    assert (save_review["state"], save_review["actor"], save_review["rule"]) == (
        "confirmed", "code", RULE_TEXT_JEV_DOUBT)


# -- Rule 8: publish-blocking picture decision withheld as credential-like -> content -------------

def test_rule_withheld_picture_settles_content_not_verified(store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW},
               text="Login screenshot: password = Zx81-hunter22")
    job = run_diagrams(store, root, fake)
    summary = decide(store, job, never_jev)
    assert summary["ladder"]["waiting_for_claude"] == 0
    assert queues.person_queue(store, job)["count"] == 0
    assert summary["ladder"]["settled_by_rule"]["rules"][RULE_WITHHELD_PICTURE] == 1
    assert pending_pictures(store, job)["count"] == 0
    resolved = current(store.load(job))
    (picture,) = resolved.pictures.values()
    assert picture.state == "not verified"
    assert picture_counts(resolved)["waiting"] == {
        "decide": 0, "transcription": 0, "second_look": 0, "person": 0}
    with pytest.raises(TranscriptionError, match="waiting for transcription"):
        transcribe_pictures(store, job, reader(fake), [flow_transcription(picture.id)])
    (decision,) = store.load(job).decisions
    assert (decision.kind, decision.status, decision.actor, decision.choice, decision.why,
            decision.rule) == ("picture", "decided", "code", "content", "not verified",
                               RULE_WITHHELD_PICTURE)
    (pic_entry,) = [e for e in diagram_ledger(store, job) if e["kind"] == "picture"]
    assert (pic_entry["rule"], pic_entry["state"], pic_entry["reason"]) == (
        RULE_WITHHELD_PICTURE, "gap", "not verified")
    assert "hunter22" not in json.dumps(stored_decisions(store, job))


def test_cli_answer_with_confirmed_labels_settles_picture_check(
        store, root, fake, world, capsys):
    job, _ = transcribed(store, root, fake, world, nodes=[
        {"id": "a", "label": "Billing Engine"}, {"id": "b", "label": "Invoice Queue"}])
    (waiting,) = queues.pending(store, job)["decisions"]
    assert main([
        "--jobs-dir", str(store.directory), "answer", job, waiting["id"], "confirm",
        "--reason", "checked picture", "--confirmed", "Billing Engine",
        "--confirmed", "Invoice Queue",
    ]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["decided"] == 1 and out["next"] == "decide"
    assert out["settled_by_rule"]["rules"][RULE_PICTURE_CHECK_SECOND_LOOK] == 1


# -- Non-matching disagreements still reach the person queue --------------------------------------

def test_handler_disagreement_still_reaches_person_queue(store, root):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scan_folder(root, store)["job"]
    decide(store, job, b.FakeJev(lambda state: ("table", 0.7)), thresholds=FLOORS)
    (waiting,) = queues.pending(store, job)["decisions"]
    reply = queues.answer(store, job, [
        {"id": waiting["id"], "choice": "mapping", "reason": "it maps fields"}])
    assert reply["sent_to_person"] == 1 and reply["settled_by_rule"]["count"] == 0
    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "disagreement"


def test_reverse_geometric_edge_disagreement_still_reaches_person_queue(store, root, fake):
    sl.deck(root / "Widget Interfaces v1.0.pptx", [sl.interfaces()])
    job = run_diagrams(store, root, fake)
    # Jev leans `holds` (0.85) and Claude says `wrong` -> NOT Rule 2 (which is Jev wrong / Claude holds).
    decide(store, job, b.BatchJev(
        lambda q, state: ("holds" if "Planner -> Broker" in q["instructions"] else "silent", 0.85)))
    waiting = queues.pending(store, job, 10)["decisions"]
    reply = queues.answer(store, job, [
        {"id": waiting[0]["id"], "choice": "wrong", "reason": "legend arrow"},
        *({"id": d["id"], "choice": "holds", "reason": "real arrow"} for d in waiting[1:]),
    ])
    assert reply["sent_to_person"] == 1 and reply["settled_by_rule"]["count"] == 0
    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "disagreement" and item["options"] == ["holds", "wrong"]


def test_confirmed_argument_refused_on_non_check_decision(store, root):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scan_folder(root, store)["job"]
    decide(store, job, b.FakeJev(lambda state: ("table", 0.5)), thresholds=FLOORS)
    (waiting,) = queues.pending(store, job)["decisions"]
    with pytest.raises(LadderError, match="confirmed"):
        queues.answer(store, job, [
            {"id": waiting["id"], "choice": "table", "reason": "rows", "confirmed": ["x"]}])


# -- Person-queue limit unchanged for every other kind --------------------------------------------

def test_person_queue_limit_is_unchanged_for_other_kinds(store, root):
    total = LIST_LIMIT + 3
    for i in range(total):
        b.write(root / f"note-{i:02d}.one", b.ONENOTE)
        b.workbook(root / f"sheet-{i:02d}.xlsx", {"A": [["Gadget", f"Col {i}"], ["1", str(i)]]})
    job = scan_folder(root, store)["job"]
    decide(store, job, b.FakeJev(lambda state: ("table", 0.7)), thresholds=FLOORS)
    waiting = queues.pending(store, job, limit=total + 5)["decisions"]
    queues.answer(store, job, [
        {"id": d["id"], "choice": "mapping", "reason": "mapping"} for d in waiting])
    for i in range(total):
        queues.report_failed_check(store, job, f"note-{i:02d}.one", "count", ["mismatch"])
        queues.report_card_override(
            store, job, card=f"widget/card-{i:02d}", product="widget",
            correction="Updated tolerance.", rationale="Source differs.", evidence=[f"note-{i:02d}.one"])
    queue = queues.person_queue(store, job)
    assert PERSON_KINDS == ("disagreement", "failed-check", "card-override", "unhandled-file")
    assert queue["count"] == 4 * total
    assert queue["kinds"] == dict.fromkeys(PERSON_KINDS, total)
    # Each of the 4 kinds lists at most LIST_LIMIT items, and not_listed holds the rest.
    assert len(queue["items"]) == 4 * LIST_LIMIT
    assert queue["not_listed"] == 4 * (total - LIST_LIMIT)
    for kind in PERSON_KINDS:
        assert sum(1 for item in queue["items"] if item["kind"] == kind) == LIST_LIMIT


def test_summary_lists_all_standing_rules_even_when_zero(store, root):
    b.write(root / "a.md", "# a")
    job = scan_folder(root, store)["job"]
    settled = coverage(store, job)["ladder"]["settled_by_rule"]
    assert settled["count"] == 0
    assert list(settled["rules"]) == list(STANDING_RULES)
    assert len(STANDING_RULES) == 9
    assert all(count == 0 for count in settled["rules"].values())


def test_bad_confirmed_value_applies_none_of_the_batch(store, root, fake, world):
    job, _ = transcribed(store, root, fake, world, nodes=[
        {"id": "a", "label": "Billing Engine"}, {"id": "b", "label": "Invoice Queue"}])
    (waiting,) = queues.pending(store, job)["decisions"]
    with pytest.raises(LadderError, match="confirmed"):
        queues.answer(store, job, [{
            "id": waiting["id"], "choice": "confirm", "reason": "checked",
            "confirmed": "Billing Engine"}])
    assert len(queues.pending(store, job)["decisions"]) == 1


def test_unknown_standing_rule_in_stored_decision_fails_ladder_gate(store, root):
    b.write(root / "a.md", "# a")
    job = scan_folder(root, store)["job"]
    b.write(root / "c.one", b.ONENOTE)
    job = scan_folder(root, store)["job"]
    decide(store, job, b.no_jev)
    path = store.directory / job / "decisions.jsonl"
    record = json.loads(path.read_text(encoding="ascii").splitlines()[-1])
    record["rule"] = "invented-rule"
    path.write_text(json.dumps(record) + "\n", encoding="ascii")
    with pytest.raises(LadderBug, match="invented-rule"):
        coverage(store, job)



def test_confirm_without_confirmed_labels_is_refused_and_applies_nothing(
        store, root, fake, world):
    job, _ = transcribed(store, root, fake, world, nodes=[
        {"id": "a", "label": "Billing Engine"}, {"id": "b", "label": "Invoice Queue"}])
    (waiting,) = queues.pending(store, job)["decisions"]
    with pytest.raises(LadderError, match="confirmed"):
        queues.answer(store, job, [
            {"id": waiting["id"], "choice": "confirm", "reason": "looks fine"}])
    assert len(queues.pending(store, job)["decisions"]) == 1
    assert queues.person_queue(store, job)["count"] == 0
    assert records(store, job) == {}


def test_a_second_look_is_told_how_many_flagged_labels_it_was_not_shown(
        store, root, fake, world):
    labels = [f"Gadget part {number:03d}" for number in range(200)]
    job, _ = transcribed(store, root, fake, world, edges=[],
                         nodes=[{"id": f"n{n}", "label": label} for n, label in enumerate(labels)])
    (waiting,) = queues.pending(store, job)["decisions"]
    shown_labels = waiting["excerpt"]["flagged_labels"]
    hidden = waiting["excerpt"]["flagged_labels_not_listed"]
    assert hidden > 0 and len(shown_labels) + hidden == len(labels)
    assert shown_labels == labels[:len(shown_labels)]
    reply = queues.answer(store, job, [{
        "id": waiting["id"], "choice": "confirm", "confirmed": shown_labels,
        "reason": "every label that I was shown is on the picture"}])
    assert reply["sent_to_person"] == 1 and reply["settled_by_rule"]["count"] == 0
    (item,) = queues.person_queue(store, job)["items"]
    assert f"confirmed {len(shown_labels)} of {len(labels)} flagged labels" in item["why"]


# -- Applying the rules to a job that already holds open items -----------------------------------

def bloat_job(store, tmp_path, name, jev):
    folder = tmp_path / name
    folder.mkdir()
    job = single(store, folder, SIGN_OFF)
    decide(store, job, Nouls(lambda _: jev), thresholds=BLOAT_FLOORS)
    legacy_pending_bloat(store, job)
    return job


@pytest.mark.parametrize(("jev", "claude", "rule"), [
    (0.25, "keep", RULE_BLOAT_JEV_REMOVE),
    (0.75, "remove", RULE_BLOAT_JEV_KEEP),
])
def test_apply_rules_settles_a_queued_bloat_disagreement_as_the_live_path_does(
        store, tmp_path, jev, claude, rule):
    live = bloat_job(store, tmp_path, "live", jev)
    (waiting,) = queues.pending(store, live)["decisions"]
    queues.answer(store, live, [{"id": waiting["id"], "choice": claude, "reason": "because"}])
    queued = bloat_job(store, tmp_path, "queued", jev)
    legacy_disagreement(store, queued, "bloat", claude, "because")
    assert queues.person_queue(store, queued)["count"] == 1
    summary = apply_standing_rules(store, queued)
    assert (summary["settled"], summary["left_for_person"], summary["dry_run"]) == (1, 0, False)
    assert summary["rules"][rule] == 1 and sum(summary["rules"].values()) == 1
    (expected,) = store.load(live).decisions
    (decision,) = store.load(queued).decisions
    assert (decision.status, decision.actor, decision.choice, decision.rule, decision.why) == (
        expected.status, expected.actor, expected.choice, expected.rule, expected.why)
    assert decision.person_kind is None and decision.steps[-1]["outcome"] == "settled"
    assert queues.person_queue(store, queued)["count"] == 0
    assert SIGN_OFF in text_of(store, queued) and removed(store, queued) == []
    assert coverage(store, queued)["ladder"]["settled_by_rule"]["rules"][rule] == 1
    again = apply_standing_rules(store, queued)
    assert (again["settled"], again["left_for_person"]) == (0, 0)


def test_apply_rules_dry_run_reports_and_writes_nothing(store, tmp_path):
    job = bloat_job(store, tmp_path, "queued", 0.25)
    legacy_disagreement(store, job, "bloat", "keep", "because")
    directory = store.directory / job
    before = {f: f.read_bytes() for f in directory.rglob("*") if f.is_file()}
    summary = apply_standing_rules(store, job, dry_run=True)
    assert (summary["dry_run"], summary["settled"], summary["left_for_person"]) == (True, 1, 0)
    assert summary["rules"][RULE_BLOAT_JEV_REMOVE] == 1
    assert {f: f.read_bytes() for f in directory.rglob("*") if f.is_file()} == before
    assert queues.person_queue(store, job)["count"] == 1


def withheld_again(store, job):
    """Decisions of an earlier run: withheld as credential-like and waiting for Claude."""
    for decision in store.load(job).decisions:
        decision.status, decision.actor, decision.choice = "waiting-claude", None, None
        decision.why, decision.rule, decision.escalation = "", "", SECRET_WHY
        decision.steps = decision.steps[:1]
        store.save_decision(job, decision)


def test_apply_rules_settles_a_withheld_picture_without_opening_it(store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW},
               text="Login screenshot: password = Zx81-hunter22")
    job = run_diagrams(store, root, fake)
    decide(store, job, never_jev)
    withheld_again(store, job)
    assert pending_pictures(store, job)["count"] == 1
    summary = apply_standing_rules(store, job)
    assert summary["rules"][RULE_WITHHELD_PICTURE] == 1 and summary["settled"] == 1
    assert pending_pictures(store, job)["count"] == 0
    (picture,) = current(store.load(job)).pictures.values()
    assert picture.state == "not verified"
    (decision,) = store.load(job).decisions
    assert (decision.actor, decision.choice, decision.why) == ("code", "content", "not verified")
    (pic_entry,) = [e for e in diagram_ledger(store, job) if e["kind"] == "picture"]
    assert (pic_entry["rule"], pic_entry["reason"]) == (RULE_WITHHELD_PICTURE, "not verified")
    assert apply_standing_rules(store, job)["settled"] == 0
    assert "hunter22" not in json.dumps(stored_decisions(store, job))


def test_apply_rules_settles_withheld_edges_wrong_not_verified(store, root, fake):
    sl.deck(root / "Widget Interfaces v1.0.pptx", [
        sl.interfaces() + sl.text(30, (5, 72, 60, 3), "password = Zx81-hunter22")])
    job = run_diagrams(store, root, fake)
    decide(store, job, never_jev)
    withheld_again(store, job)
    assert queues.pending(store, job, 10)["count"] == 4
    summary = apply_standing_rules(store, job)
    assert summary["rules"][RULE_WITHHELD_EDGE] == 4 and summary["settled"] == 4
    record = records(store, job)["acme/diagram/widget-interfaces@v1.0"]
    assert all((e["review"]["state"], e["review"]["why"]) == ("rejected", "not verified")
               for e in record["edges"])
    assert queues.pending(store, job, 10)["count"] == 0


def test_apply_rules_leaves_items_that_no_rule_covers(store, root):
    b.workbook(root / "plan.xlsx", {"Gadgets": b.UNCLEAR_ROWS})
    job = scan_folder(root, store)["job"]
    decide(store, job, b.FakeJev(lambda state: ("table", 0.7)), thresholds=FLOORS)
    (waiting,) = queues.pending(store, job)["decisions"]
    queues.answer(store, job, [
        {"id": waiting["id"], "choice": "mapping", "reason": "it maps fields"}])
    queues.report_failed_check(store, job, "plan.xlsx", "count", ["mismatch"])
    summary = apply_standing_rules(store, job)
    assert (summary["settled"], summary["left_for_person"]) == (0, 2)
    assert queues.person_queue(store, job)["count"] == 2


def test_the_apply_rules_command_prints_what_it_settled(store, tmp_path, capsys):
    job = bloat_job(store, tmp_path, "queued", 0.25)
    legacy_disagreement(store, job, "bloat", "keep", "because")
    base = ["--jobs-dir", str(store.directory), "apply-rules", job]
    assert main([*base, "--dry-run"]) == 0
    dry = json.loads(capsys.readouterr().out)
    assert (dry["dry_run"], dry["settled"], dry["left_for_person"]) == (True, 1, 0)
    assert queues.person_queue(store, job)["count"] == 1
    assert main(base) == 0
    done = json.loads(capsys.readouterr().out)
    assert (done["dry_run"], done["settled"], done["left_for_person"]) == (False, 1, 0)
    assert done["rules"][RULE_BLOAT_JEV_REMOVE] == 1
    assert queues.person_queue(store, job)["count"] == 0


def test_apply_rules_leaves_a_picture_dispute_between_claude_and_its_own_earlier_answer(
        store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    job = run_diagrams(store, root, fake)
    decide(store, job, b.BatchJev(lambda q, s: ("content", 0.85)))
    transcribe_pictures(store, job, reader(fake), [flow_transcription(the_picture(store, job))])
    (decision,) = store.load(job).decisions
    assert (decision.actor, decision.choice) == ("claude", "content")
    legacy_disagreement(store, job, "picture", "decoration", "a banner")
    summary = apply_standing_rules(store, job)
    assert (summary["settled"], summary["left_for_person"]) == (0, 1)
    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "disagreement"


def assert_withheld_picture_is_never_handed_out(store, job, fake):
    assert pending_pictures(store, job)["count"] == 0
    resolved = current(store.load(job))
    (picture,) = resolved.pictures.values()
    assert (picture.state, picture.reason) == ("not verified", "not verified")
    assert picture_counts(resolved)["waiting"] == {
        "decide": 0, "transcription": 0, "second_look": 0, "person": 0}
    (pic_entry,) = [e for e in diagram_ledger(store, job) if e["kind"] == "picture"]
    assert (pic_entry["state"], pic_entry["reason"]) == ("gap", "not verified")
    with pytest.raises(TranscriptionError, match="waiting for transcription"):
        transcribe_pictures(store, job, reader(fake), [flow_transcription(picture.id)])
    assert "hunter22" not in json.dumps([d.record() for d in store.load(job).decisions])


def test_a_withheld_picture_that_skips_decide_is_not_verified_either(store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW},
               text="Login screenshot: password = Zx81-hunter22",
               classes={"rId1": ("flow_chart", 0.99)})
    job = run_diagrams(store, root, fake)
    assert_withheld_picture_is_never_handed_out(store, job, fake)
    decide(store, job, never_jev)
    assert_withheld_picture_is_never_handed_out(store, job, fake)
    assert store.load(job).decisions == []


def test_a_decision_that_goes_to_a_person_loses_the_standing_rule_that_settled_it(
        store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    job = run_diagrams(store, root, fake)
    decide(store, job, b.BatchJev(lambda q, s: ("decoration", 0.85)))
    transcribe_pictures(store, job, reader(fake), [flow_transcription(the_picture(store, job))])
    (decision,) = store.load(job).decisions
    assert (decision.actor, decision.rule) == ("code", RULE_PICTURE_CLAUDE_WINS)
    summary = coverage(store, job)["ladder"]["settled_by_rule"]
    assert summary["rules"][RULE_PICTURE_CLAUDE_WINS] == 1
    decision.claude_disputes("decoration", "a banner after all")
    store.save_decision(job, decision)
    (queued,) = store.load(job).decisions
    assert (queued.status, queued.rule) == ("waiting-person", "")
    assert coverage(store, job)["ladder"]["settled_by_rule"]["count"] == 0
    queues.settle(store, job, queued.id, "decoration", "a banner indeed")
    (settled,) = store.load(job).decisions
    assert (settled.actor, settled.rule) == ("person", "")
    assert coverage(store, job)["ladder"]["settled_by_rule"]["count"] == 0
    (pic_entry,) = [e for e in diagram_ledger(store, job) if e["kind"] == "picture"]
    assert "rule" not in pic_entry
