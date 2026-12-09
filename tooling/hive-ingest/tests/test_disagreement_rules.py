"""Standing disagreement rules: each rule settles automatically by default, records which rule
settled it and why, and can be turned off with `--no-disagreement-rules` /
`disagreement_rules=False`. Every fixture here is synthetic; Docling and Jev are fakes."""
import json
from pathlib import Path

import pytest

from hiveingest import queues
from hiveingest.cli import main
from hiveingest.diagram.extract import extract_diagrams, list_diagram_elements
from hiveingest.diagram.transcribe import transcribe_pictures
from hiveingest.docling import DoclingReader, DoclingServe, LocalDocling
from hiveingest.document.extract import extract_documents
from hiveingest.extraction import list_elements
from hiveingest.jobs import JobStore
from hiveingest.ladder import (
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
from hiveingest.routing import decide
from hiveingest.scan import scan_folder
from hiveingest.summary import LIST_LIMIT, coverage
from tests import builders as b
from tests import slidebuild as sl
from tests.fake_docling import FakeServe, serving
from tests.test_bloat import FLOORS as BLOAT_FLOORS
from tests.test_bloat import SIGN_OFF, Nouls, removed, single, text_of
from tests.test_diagrams import (
    FLOW,
    SCREEN,
    World,
    claims,
    flow_transcription,
    judge,
    never_jev,
    picture_record,
    records,
    says,
    the_picture,
    transcribed,
)
from tests.test_server import drive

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


# -- Rule 1: bloat disagreement (Jev remove, Claude keep) -> keep ---------------------------------

def test_rule_bloat_jev_remove_claude_keep_settles_keep(store, tmp_path):
    job = single(store, tmp_path, SIGN_OFF)
    decide(store, job, Nouls(lambda _: 0.25), thresholds=BLOAT_FLOORS)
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
    assert waiting["excerpt"] == {"flagged_labels": ["Billing Engine", "Invoice Queue"]}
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
    assert queues.pending(store, job)["count"] == 0
    assert queues.person_queue(store, job)["count"] == 0
    assert summary["ladder"]["settled_by_rule"]["rules"][RULE_WITHHELD_PICTURE] == 1
    (decision,) = store.load(job).decisions
    assert (decision.kind, decision.status, decision.actor, decision.choice, decision.why,
            decision.rule) == ("picture", "decided", "code", "content", "not verified",
                               RULE_WITHHELD_PICTURE)
    (pic_entry,) = [e for e in diagram_ledger(store, job) if e["kind"] == "picture"]
    assert pic_entry["rule"] == RULE_WITHHELD_PICTURE
    assert "hunter22" not in json.dumps(stored_decisions(store, job))


# -- Opt-out setting (--no-disagreement-rules / disagreement_rules=False) -------------------------

def test_opt_out_flag_on_cli_sends_disagreements_and_withheld_items_as_before(
        store, root, fake, world, capsys):
    # Withheld picture stays waiting-claude when --no-disagreement-rules is passed.
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW},
               text="Login screenshot: password = Zx81-hunter22")
    job = run_diagrams(store, root, fake)
    assert main(["--jobs-dir", str(store.directory), "--no-disagreement-rules",
                 "decide", job]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ladder"]["waiting_for_claude"] == 1
    assert out["ladder"]["settled_by_rule"]["count"] == 0


def test_opt_out_flag_on_cli_bloat_answer_sends_to_person_queue(store, tmp_path, capsys):
    job = single(store, tmp_path, SIGN_OFF)
    decide(store, job, Nouls(lambda _: 0.25), thresholds=BLOAT_FLOORS)
    (waiting,) = queues.pending(store, job)["decisions"]
    assert main(["--jobs-dir", str(store.directory), "--no-disagreement-rules",
                 "answer", job, waiting["id"], "keep", "--reason", "needed"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["sent_to_person"] == 1 and out["person_queue"]["kinds"]["disagreement"] == 1
    assert out["settled_by_rule"]["count"] == 0


def test_opt_out_flag_on_mcp_server_sends_failed_picture_check_to_person_queue(
        tmp_path, fake, world):
    folder = tmp_path / "in"
    world.word(folder / "Widget Design v1.0.docx", {"rId1": FLOW},
               classes={"rId1": ("flow_chart", 0.99)})
    job_arg = lambda done: {"job": done[0]["job"]}
    _, results = drive(tmp_path / "jobs", [
        ("scan_folder", {"path": str(folder)}),
        ("extract_documents", lambda done: {"job": done[0]["job"], "namespace": "acme"}),
        ("extract_diagrams", job_arg),
        ("pending_pictures", job_arg),
        ("transcribe_pictures", lambda done: {
            "job": done[0]["job"],
            "pictures": [flow_transcription(done[3]["pictures"][0]["id"], nodes=[
                {"id": "a", "label": "Order Planner"}, {"id": "b", "label": "Billing Engine"}])]}),
        ("pending_decisions", job_arg),
        ("person_queue", job_arg),
    ], "--docling-url", fake.url, "--no-disagreement-rules")
    waiting, queue = results[5], results[6]
    assert waiting["count"] == 0
    assert queue["count"] == 1 and queue["kinds"]["failed-check"] == 1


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


def test_summary_lists_all_eight_standing_rules_even_when_zero(store, root):
    b.write(root / "a.md", "# a")
    job = scan_folder(root, store)["job"]
    settled = coverage(store, job)["ladder"]["settled_by_rule"]
    assert settled["count"] == 0
    assert list(settled["rules"]) == list(STANDING_RULES)
    assert len(STANDING_RULES) == 8
    assert all(count == 0 for count in settled["rules"].values())


def test_opt_out_turns_off_bloat_jev_keep_and_picture_lean_rules(store, root, fake, world, tmp_path):
    # Bloat Jev=keep, Claude=remove -> person queue when rules are off.
    bloat_dir = tmp_path / "bloat"
    bloat_dir.mkdir()
    bloat_job = single(store, bloat_dir, SIGN_OFF)
    decide(store, bloat_job, Nouls(lambda _: 0.75), thresholds=BLOAT_FLOORS)
    (waiting,) = queues.pending(store, bloat_job)["decisions"]
    reply = queues.answer(
        store, bloat_job,
        [{"id": waiting["id"], "choice": "remove", "reason": "looks like a form"}],
        disagreement_rules=False)
    assert reply["sent_to_person"] == 1 and reply["settled_by_rule"]["count"] == 0

    # Picture Jev leans decoration, Claude transcribes content -> person queue when rules are off.
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    pic_job = run_diagrams(store, root, fake)
    decide(store, pic_job, b.BatchJev(lambda q, s: ("decoration", 0.85)), disagreement_rules=False)
    transcribe_pictures(
        store, pic_job, reader(fake), [flow_transcription(the_picture(store, pic_job))],
        disagreement_rules=False)
    (item,) = queues.person_queue(store, pic_job)["items"]
    assert (item["kind"], item["options"]) == ("disagreement", ["decoration", "content"])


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

