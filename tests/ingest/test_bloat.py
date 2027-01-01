"""The bloat pass over document records: code rules, picture hashes, the grey zone on the
ladder, the check after it and the restore by correction. Every file and text here is invented,
and Jev is a fake: no test reaches a network."""
import hashlib
import json

import pytest
import yaml

from hive.gen.corrections import correction_to_record
from hive.gen.systemone import VALIDATED_MODEL_ID, SystemOnePermanent, SystemOneTransient
from hive.ingest import queues
from hive.ingest.bloat.clean import clean
from hive.ingest.bloat.restore import restore
from hive.ingest.cli import main
from hive.ingest.docling import DoclingReader, DoclingServe, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.document.probe import probe
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import (
    RULE_BLOAT_SAFE_KEEP,
    LadderError,
    LadderStopped,
    Thresholds,
)
from hive.ingest.routing import decide
from hive.ingest.scan import scan_folder
from hive.ingest.summary import coverage
from tests.ingest import builders as b
from tests.ingest import docxbuild as w
from tests.ingest.doclingjson import Doc
from tests.ingest.fake_docling import FakeServe, serving
from tests.ingest.test_server import drive

FLOORS = Thresholds(act=0.9, lean=0.6)
NAME = "Widget Design v1.0.pdf"
SIGN_OFF = "Your signature is required as proof of acceptance of the widget design."
LEGAL = "This widget design is confidential and proprietary to Acme."
PROSE = "The gear service polls the order queue every minute."
SHARED = "Each widget requirement is recorded with its owner and priority in the list below."


class Nouls:
    """A System One client that answers each Noul from `reply(passage)`: the probability that
    the passage carries content, an exception to raise, or None for a missing answer."""

    def __init__(self, reply=lambda passage: 0.02):
        self.reply = reply
        self.requests: list[dict] = []

    def __call__(self):
        return self

    @property
    def passages(self) -> list[str]:
        return [q["instructions"]["passage"] for r in self.requests for q in r.values()]

    def ask(self, state, questions, *, model):
        self.requests.append(questions)
        answers = {}
        for qid, question in questions.items():
            assert question["type"] == "noul"
            answered = self.reply(question["instructions"]["passage"])
            if isinstance(answered, Exception):
                raise answered
            if answered is not None:
                answers[qid] = {"type": "noul", "noul": answered}
        return {"model": model, "answers": answers}


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


def document(*body, heading: str = "Overview") -> Doc:
    """A one-page document: a heading and one paragraph for each text."""
    doc = Doc()
    doc.page(1)
    doc.heading(heading, page=1)
    for text in body:
        doc.text(text)
    return doc


def extracted(store, tmp_path, docs: dict[str, Doc]) -> tuple[str, dict]:
    """(job, the extraction summary) of a folder of PDF files that Docling reads as `docs`."""
    (tmp_path / "folder").mkdir()
    read = {}
    for name, doc in docs.items():
        read[b.titled_pdf(tmp_path / "folder" / name, name).read_bytes()] = doc.json()
    with serving(FakeServe(lambda data: read[data], pending_polls=0)) as server:
        reader = DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None))
        job = scan_folder(tmp_path / "folder", store)["job"]
        summary = extract_documents(store, job, reader, namespace="acme")
    assert summary["failed"]["count"] == 0, summary["failed"]
    return job, summary


def single(store, tmp_path, *body, **more) -> str:
    return extracted(store, tmp_path, {NAME: document(*body, **more)})[0]


def version(store, job, name: str = "widget-design"):
    (found,) = (store.directory / job / "documents" / name).iterdir()
    return found


def ledger_of(store, job, name: str = "widget-design") -> list[dict]:
    lines = (version(store, job, name) / "ledger.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def text_of(store, job, name: str = "widget-design") -> str:
    return (version(store, job, name) / "text.md").read_text()


def header_of(store, job, name: str = "widget-design") -> dict:
    return yaml.safe_load((version(store, job, name) / "record.yaml").read_text())


def removed(store, job, name: str = "widget-design") -> list[dict]:
    return [e for e in ledger_of(store, job, name) if e["state"] == "left out" and "rule" in e]


def by_rule(store, job, name: str = "widget-design") -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for entry in removed(store, job, name):
        found.setdefault(entry["rule"], []).append(entry.get("text"))
    return found


def judged(store, job, jev):
    return decide(store, job, jev, thresholds=FLOORS)


def decide_remove(store, job, reason: str = "legacy removal"):
    """Set every bloat decision of `job` to a decided removal and re-run clean(), for testing
    the post-clean safety check and restore on judged removals."""
    for decision in store.load(job).decisions:
        if decision.kind == "bloat":
            decision.person_answers("remove", reason)
            store.save_decision(job, decision)
    clean(store.load(job))


def element(store, job, text: str, name: str = "widget-design") -> dict:
    return next(e for e in ledger_of(store, job, name) if e.get("text") == text)


# -- code rules ----------------------------------------------------------------------------------

def test_the_ported_regex_rules_leave_their_lines_out_with_a_reason(store, tmp_path):
    bloat = ["Page 3 of 10", "Copyright 2030 Acme Widgets", "(c) 2030 Acme",
             "Acme Widgets. All Rights Reserved.", "......12"]
    job, summary = extracted(store, tmp_path, {NAME: document(*bloat, PROSE)})
    text = text_of(store, job)
    assert PROSE in text
    assert not any(line in text for line in bloat)
    assert by_rule(store, job) == {
        "page-number": ["Page 3 of 10"],
        "copyright": ["Copyright 2030 Acme Widgets", "(c) 2030 Acme"],
        "all-rights-reserved": ["Acme Widgets. All Rights Reserved."],
        "dot-leader": ["......12"]}
    for entry in removed(store, job):
        assert (entry["state"], entry["actor"], entry["kind"]) == ("left out", "code", "text")
        assert entry["reason"] and entry["section"] == "overview"
        assert "probability" not in entry
    assert summary["bloat"]["rules"] == {
        "all-rights-reserved": 1, "copyright": 2, "dot-leader": 1, "page-number": 1}
    # Bloat pass keeps record.yaml text_bytes in sync with the cleaned body.
    body_after = text.split("\n---\n\n", 1)[1]
    assert header_of(store, job)["text_bytes"] == len(body_after.encode("utf-8"))
    assert summary["bloat"]["actors"] == {"code": 5}
    assert summary["left_out"]["count"] == 5 and summary["elements"]["left out"] == 5
    assert header_of(store, job)["elements"]["left out"] == 5


@pytest.mark.parametrize("notice, rule", [
    ("© 2030 Acme", "copyright"),
    ("(C)2030 Acme Widgets, Inc.", "copyright"),
    ("Copyright © 2019-2030 Acme and its affiliates. All rights reserved.", "copyright"),
    ("COPYRIGHT 2030 ACME WIDGETS PLC", "copyright"),
    ("All rights reserved.", "all-rights-reserved"),
    ("© Acme Widgets. All Rights Reserved.", "all-rights-reserved"),
])
def test_a_standalone_notice_is_left_out_by_code(store, tmp_path, notice, rule):
    job = single(store, tmp_path, notice, PROSE)
    assert by_rule(store, job) == {rule: [notice]}


def test_an_item_with_the_enumerator_c_is_no_copyright_line(store, tmp_path):
    item = ("(c) The consumer retries every 1000 ms before it moves the message to the "
            "dead-letter queue.")
    job = single(store, tmp_path, item)
    judged(store, job, b.no_jev)
    assert item in text_of(store, job) and removed(store, job) == []


@pytest.mark.parametrize("passage", [
    ("This document is the property of Acme. All Rights Reserved. The integration calls the "
     "gear API v2 over HTTPS."),
    "© 2030 Acme. The integration calls the gear API v2 over HTTPS.",
    "Copyright checks run on each upload and time out after 3000 ms.",
    "(c) 2000 messages are buffered before a flush.",
    "(c)2030 messages are buffered before a flush.",
])
def test_a_line_that_says_more_than_a_notice_goes_to_the_grey_zone(store, tmp_path, passage):
    job = single(store, tmp_path, passage)
    assert removed(store, job) == [] and passage in text_of(store, job)
    jev = Nouls(lambda _: 0.5)
    judged(store, job, jev)
    assert jev.passages == [passage]
    assert queues.pending(store, job)["decisions"] == []
    (decision,) = store.load(job).decisions
    assert (decision.kind, decision.actor, decision.choice, decision.rule) == (
        "bloat", "code", "keep", RULE_BLOAT_SAFE_KEEP)
    assert passage in text_of(store, job) and removed(store, job) == []


def test_the_rules_take_whole_lines_only_and_never_code(store, tmp_path):
    doc = document("The widget page count is Page 3 of 10 in the sample.",
                   "Gear intro.\nPage 4 of 10\nGear outro.")
    doc.text("Copyright 2030 Acme", "code")
    job, _ = extracted(store, tmp_path, {NAME: doc})
    text = text_of(store, job)
    assert "Page 3 of 10 in the sample" in text
    assert "Gear intro.\nGear outro." in text and "Page 4 of 10" not in text
    assert "```\nCopyright 2030 Acme\n```" in text
    (cut,) = removed(store, job)
    assert (cut["kind"], cut["rule"], cut["text"]) == ("line", "page-number", "Page 4 of 10")
    assert cut["cut_of"].endswith("#p2")


def test_a_passage_with_a_tracked_change_is_not_touched(store, tmp_path):
    folder = tmp_path / "folder"
    w.docx(folder / "Widget Design v1.0.docx",
           w.p("Overview", style="Heading1") + w.p("Page 1 of ", w.change("ins", 1, "2")))
    doc = document("Page 1 of \U001000002\U00100001")
    with serving(FakeServe(doc.json(), pending_polls=0)) as server:
        reader = DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None))
        job = scan_folder(folder, store)["job"]
        extract_documents(store, job, reader)
    assert "Page 1 of {++2++}" in text_of(store, job)
    assert removed(store, job) == []


def test_the_probe_names_the_entries_of_a_table_of_contents(tmp_path):
    path = w.docx(tmp_path / "a.docx", w.p("Contents", style="TOCHeading")
                  + w.p("1 Purpose\t4", style="TOC1") + w.p("Purpose", style="Heading1"))
    counted = probe(path.read_bytes(), "docx")
    assert counted.contents_entries == ("Contents", "1 Purpose 4")


def test_the_contents_entries_of_a_word_file_are_dot_leaders(store, tmp_path):
    folder = tmp_path / "folder"
    w.docx(folder / "Widget Design v1.0.docx",
           w.p("1 Purpose\t4", style="TOC1") + w.p("Purpose", style="Heading1") + w.p(PROSE))
    doc = Doc()
    doc.text("1\tPurpose\t4")
    doc.heading("Purpose")
    doc.text(PROSE)
    with serving(FakeServe(doc.json(), pending_polls=0)) as server:
        reader = DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None))
        job = scan_folder(folder, store)["job"]
        extract_documents(store, job, reader)
    assert by_rule(store, job) == {"contents-entry": ["1\tPurpose\t4"]}
    assert "Purpose\t4" not in text_of(store, job) and PROSE in text_of(store, job)


# -- picture hashes ------------------------------------------------------------------------------

def test_a_repeated_picture_is_left_out_after_its_first_place(store, tmp_path):
    doc = document(PROSE)
    doc.picture(b"flow", caption="Figure 1: the flow")
    doc.heading("Setup")
    doc.picture(b"flow", caption="Figure 2: the flow again")
    doc.picture(b"flow")
    doc.picture(b"other")
    job, _ = extracted(store, tmp_path, {NAME: doc})
    repeats = removed(store, job)
    assert [(e["kind"], e["rule"], e["actor"]) for e in repeats] == [
        ("figure", "repeated-picture", "code")] * 2
    assert {e["same_as"] for e in repeats} == {"acme/doc/widget-design@v1.0#fig01"}
    assert {e["sha256"] for e in repeats} == {hashlib.sha256(b"flow").hexdigest()}
    text = text_of(store, job)
    assert "[[figure fig01]]" in text and "[[figure fig04]]" in text
    assert "[[figure fig02]]" not in text and "[[figure fig03]]" not in text
    assert "Figure 2: the flow again" in text
    figures = {f["id"]: f for f in header_of(store, job)["figures"]}
    assert figures["fig02"]["state"] == "left out"
    assert figures["fig02"]["same_as"].endswith("#fig01")
    assert figures["fig01"]["state"] == figures["fig04"]["state"] == "gap"
    restore(store, job, "acme/doc/widget-design@v1.0#fig03", "this place matters")
    assert "[[figure fig03]]" in text_of(store, job)
    figures = {f["id"]: f for f in header_of(store, job)["figures"]}
    assert figures["fig03"]["state"] == "gap" and "same_as" not in figures["fig03"]


def test_a_picture_that_is_a_header_logo_in_any_record_is_left_out(store, tmp_path):
    first = document(PROSE)
    first.picture(b"logo")
    second = document(PROSE + " Again.")
    header = second.furniture("page header")
    second.picture(b"logo", parent=header, layer="furniture")
    job, _ = extracted(store, tmp_path, {"Alpha v1.0.pdf": first, "Beta v1.0.pdf": second})
    (repeat,) = removed(store, job, "alpha")
    assert (repeat["rule"], repeat["same_as"]) == ("repeated-picture", "acme/doc/beta@v1.0#left-1")
    assert "[[figure fig01]]" not in text_of(store, job, "alpha")


def test_page_furniture_counts_as_a_rule_of_its_own(store, tmp_path):
    doc = document(PROSE)
    footer = doc.furniture("page footer")
    doc.text("Last changed: 01/02/2030", parent=footer, layer="furniture")
    _, summary = extracted(store, tmp_path, {NAME: doc})
    assert summary["bloat"]["rules"] == {"furniture": 1}
    assert summary["bloat"]["actors"] == {"code": 1}


# -- the check after the clean stage -------------------------------------------------------------

def test_a_removal_that_would_take_the_last_copy_of_an_identifier_is_restored(store, tmp_path):
    only = "Copyright 2030 Acme, WID_ORD_ONLY_Q"
    twice = "Copyright 2030 Acme, WID_ORD_GEAR_Q"
    doc = document(only, twice)
    doc.table([["Name", "Topic"], ["Gear", "WID_ORD_GEAR_Q"]])
    job, summary = extracted(store, tmp_path, {NAME: doc})
    assert only in text_of(store, job) and twice not in text_of(store, job)
    kept = next(e for e in ledger_of(store, job) if "check" in e)
    assert (kept["state"], kept["check"]["rule"], kept["check"]["actor"]) == (
        "recorded", "copyright", "code")
    assert "WID_ORD_ONLY_Q" in kept["check"]["why"]
    assert (summary["bloat"]["kept_by_check"], summary["bloat"]["removed"]) == (1, 1)
    assert coverage(store, job)["bloat"]["kept_by_check"] == 1
    assert "| t1.r1 | Gear | WID_ORD_GEAR_Q |" in text_of(store, job)


@pytest.mark.parametrize("passage, name", [
    ("Confidential note: legacy consumers still read order_created.", "order_created"),
    ("Copyright 2030 Acme - ORDER_CREATED", "ORDER_CREATED"),
    ("Gear intro.\nCopyright 2030 Acme - ORDER_CREATED", "ORDER_CREATED"),
])
def test_a_longer_name_is_no_copy_of_an_identifier(store, tmp_path, passage, name):
    doc = document(passage)
    doc.table([["Topic"], [f"{name}_v2"]])
    job, _ = extracted(store, tmp_path, {NAME: doc})
    judged(store, job, Nouls())
    if "Confidential" in passage:
        decide_remove(store, job)
    assert passage in text_of(store, job) and removed(store, job) == []
    (kept,) = [e for e in ledger_of(store, job) if "check" in e]
    assert name in kept["check"]["why"]


def test_a_table_name_with_a_soft_hyphen_in_it_is_still_in_its_row(store, tmp_path):
    doc = document("Page 1 of 2")
    doc.table([["Topic"], ["order_created\u00adevent"]])
    job, _ = extracted(store, tmp_path, {NAME: doc})
    assert by_rule(store, job) == {"page-number": ["Page 1 of 2"]}
    assert "| t1.r1 | order_createdevent |" in text_of(store, job)


def test_no_rule_ever_takes_a_table_row(store, tmp_path):
    doc = document(PROSE)
    doc.table([["Note"], ["Page 3 of 10"], ["Copyright 2030 Acme. All Rights Reserved."]])
    job, _ = extracted(store, tmp_path, {NAME: doc})
    assert removed(store, job) == []
    assert "| t1.r1 | Page 3 of 10 |" in text_of(store, job)


# -- the grey zone -------------------------------------------------------------------------------

def test_only_the_grey_zone_is_asked_in_one_request(store, tmp_path):
    doc = document(PROSE, LEGAL, SIGN_OFF, "<Insert the widget owner here>")
    doc.heading("Dependencies")
    doc.text("N/A")
    doc.heading("Security")
    doc.text("Tokens rotate daily.")
    doc.heading("Inventory")
    doc.table([["Name"], ["Gear"]])
    job, _ = extracted(store, tmp_path, {NAME: doc})
    jev = Nouls()
    summary = judged(store, job, jev)
    assert len(jev.requests) == 1
    assert sorted(jev.passages) == sorted(
        [LEGAL, SIGN_OFF, "<Insert the widget owner here>", "Dependencies\nN/A"])
    (question, *_) = jev.requests[0].values()
    assert question["instructions"]["question"] == (
        "Does this passage carry product or design content?")
    assert summary["run"]["jev_asked"] == 4
    # Boilerplate is keep-only: Jev remove at 0.98 never removes any passage.
    assert removed(store, job) == []
    assert summary["bloat"]["removed"] == 0
    assert summary["ladder"]["settled_by_rule"]["rules"][RULE_BLOAT_SAFE_KEEP] == 4
    for decision in store.load(job).decisions:
        assert (decision.actor, decision.choice, decision.rule) == (
            "code", "keep", RULE_BLOAT_SAFE_KEEP)
        jev_step = next(s for s in decision.steps if s["actor"] == "jev")
        assert jev_step["answer"] == "remove"
        assert jev_step["probabilities"]["remove"] == pytest.approx(0.98)
    text = text_of(store, job)
    assert PROSE in text and LEGAL in text and SIGN_OFF in text and "{#dependencies}" in text
    assert "{#security}" in text
    assert [s["id"] for s in header_of(store, job)["sections"]] == [
        "overview", "dependencies", "security", "inventory"]
    assert coverage(store, job)["bloat"] == summary["bloat"]


@pytest.mark.parametrize("passage", [
    "The subscriber sends an acknowledgment back to the subscription.",
    "Acknowledgement of each message happens within ten seconds.",
])
def test_the_acknowledgment_of_a_message_is_no_sign_off(store, tmp_path, passage):
    job = single(store, tmp_path, passage)
    judged(store, job, b.no_jev)
    assert store.load(job).decisions == []


@pytest.mark.parametrize("passage", [
    "Acknowledgement and acceptance of the widget estimate.",
    "Acknowledgement: Widget Design",
    "Approved by: the widget owner",
    "Client Sign-Off",
])
def test_the_words_of_a_sign_off_block_are_asked(store, tmp_path, passage):
    job = single(store, tmp_path, passage)
    jev = Nouls(lambda _: 0.97)
    judged(store, job, jev)
    assert jev.passages == [passage]


def test_text_that_two_document_families_share_is_asked_as_template_text(store, tmp_path):
    docs = {NAME: document(SHARED, PROSE), "Gizmo Design v1.0.pdf": document(SHARED),
            "Widget Design v1.1.pdf": document(PROSE)}
    job, _ = extracted(store, tmp_path, docs)
    jev = Nouls()
    judged(store, job, jev)
    assert jev.passages == [SHARED]
    assert SHARED in text_of(store, job, "gizmo-design")
    (decision,) = store.load(job).decisions
    assert (decision.actor, decision.choice, decision.rule) == (
        "code", "keep", RULE_BLOAT_SAFE_KEEP)


def test_one_passage_in_many_versions_is_one_question(store, tmp_path):
    docs = {f"Widget Design v1.{n}.pdf": document(SIGN_OFF, f"Change {n}.") for n in range(3)}
    job, _ = extracted(store, tmp_path, docs)
    jev = Nouls()
    judged(store, job, jev)
    assert jev.passages == [SIGN_OFF]
    for found in (store.directory / job / "documents" / "widget-design").iterdir():
        assert SIGN_OFF in (found / "text.md").read_text()
    judged(store, job, b.no_jev)


def test_a_sure_yes_keeps_the_passage_and_a_second_run_asks_nothing(store, tmp_path):
    job = single(store, tmp_path, LEGAL)
    written = (version(store, job) / "ledger.jsonl").stat().st_ino
    judged(store, job, Nouls(lambda _: 0.97))
    # A record that no removal changes is not written again.
    assert (version(store, job) / "ledger.jsonl").stat().st_ino == written
    assert LEGAL in text_of(store, job) and removed(store, job) == []
    (decision,) = store.load(job).decisions
    assert (decision.kind, decision.status, decision.actor, decision.choice) == (
        "bloat", "decided", "jev", "keep")
    assert decision.steps[-1]["probabilities"] == pytest.approx({"keep": 0.97, "remove": 0.03})
    assert decision.steps[-1]["model"] == VALIDATED_MODEL_ID
    judged(store, job, b.no_jev)


@pytest.mark.parametrize("content", [0.01, 0.2, 0.5, 0.8])
def test_an_unsure_or_remove_answer_settles_safe_keep_and_keeps_jev_step(store, tmp_path, content):
    job = single(store, tmp_path, PROSE, SIGN_OFF)
    judged(store, job, Nouls(lambda _: content))
    assert SIGN_OFF in text_of(store, job) and removed(store, job) == []
    assert queues.pending(store, job)["decisions"] == []
    assert queues.person_queue(store, job)["count"] == 0
    (decision,) = store.load(job).decisions
    assert (decision.kind, decision.status, decision.actor, decision.choice, decision.rule) == (
        "bloat", "decided", "code", "keep", RULE_BLOAT_SAFE_KEEP)
    jev_step = next(s for s in decision.steps if s["actor"] == "jev")
    assert jev_step["probabilities"] == pytest.approx({"keep": content, "remove": 1.0 - content})
    assert decision.elements == ["acme/doc/widget-design@v1.0#p2"]
    excerpt = decision.excerpt
    assert (excerpt["passage"], excerpt["section"], excerpt["before"]) == (
        SIGN_OFF, "Overview", PROSE)
    assert decision.subjects == [NAME]


def test_clean_applies_a_decided_bloat_removal(store, tmp_path):
    job = single(store, tmp_path, SIGN_OFF)
    judged(store, job, Nouls(lambda _: 0.5))
    (decision,) = store.load(job).decisions
    decision.decide("claude", "remove", "a sign-off")
    decision.rule = ""
    store.save_decision(job, decision)
    clean(store.load(job))
    (entry,) = removed(store, job)
    assert (entry["actor"], entry["rule"]) == ("claude", "sign-off")
    assert "a sign-off" in entry["reason"] and "probability" not in entry
    assert SIGN_OFF not in text_of(store, job)


@pytest.mark.parametrize("reply", [
    lambda _: SystemOneTransient("429"), lambda _: None, lambda _: 1.5])
def test_a_jev_failure_keeps_the_passage_by_safe_keep(store, tmp_path, reply):
    job = single(store, tmp_path, SIGN_OFF)
    judged(store, job, Nouls(reply))
    assert queues.pending(store, job)["decisions"] == []
    (decision,) = store.load(job).decisions
    assert (decision.kind, decision.actor, decision.choice, decision.rule) == (
        "bloat", "code", "keep", RULE_BLOAT_SAFE_KEEP)
    assert SIGN_OFF in text_of(store, job) and removed(store, job) == []


def test_a_permanent_jev_error_stops_the_run_and_keeps_the_code_removals(store, tmp_path):
    job = single(store, tmp_path, SIGN_OFF, "Page 1 of 2")
    with pytest.raises(LadderStopped):
        judged(store, job, Nouls(lambda _: SystemOnePermanent("401")))
    assert [e["rule"] for e in removed(store, job)] == ["page-number"]
    judged(store, job, Nouls())
    assert [e["rule"] for e in removed(store, job)] == ["page-number"]
    assert SIGN_OFF in text_of(store, job)


def test_no_stored_decision_is_replaced_after_a_stopped_run(store, tmp_path):
    credential = "Confidential: the token is -----BEGIN PRIVATE KEY----- here"
    job = single(store, tmp_path, SIGN_OFF, credential, "Page 1 of 2")
    with pytest.raises(LadderStopped):
        judged(store, job, Nouls(lambda _: SystemOnePermanent("401")))
    (kept,) = store.load(job).decisions
    restore(store, job, element(store, job, "Page 1 of 2")["id"], "the count matters")
    queues.report_failed_check(store, job, NAME, "count", ["one page short"])
    judged(store, job, Nouls())
    judged(store, job, b.no_jev)
    decisions = store.load(job).decisions
    assert sorted((d.kind, d.actor or "") for d in decisions) == [
        ("bloat", "code"), ("bloat", "code"), ("check", ""), ("restore", "person")]
    assert next(d for d in decisions if d.id == kept.id).record() == kept.record()
    text = text_of(store, job)
    assert SIGN_OFF in text and credential in text and "Page 1 of 2" in text


def test_a_passage_that_reads_like_a_credential_never_reaches_jev(store, tmp_path):
    job = single(store, tmp_path, "Confidential: the token is -----BEGIN PRIVATE KEY----- here")
    judged(store, job, b.no_jev)
    (decision,) = store.load(job).decisions
    assert (decision.actor, decision.choice) == ("code", "keep")


def test_context_that_reads_like_a_credential_is_not_sent_with_a_passage(store, tmp_path):
    marker = "-----BEGIN PRIVATE KEY-----"
    job = single(store, tmp_path, f"The key block starts with {marker} here.", SIGN_OFF)
    jev = Nouls()
    judged(store, job, jev)
    assert jev.passages == [SIGN_OFF]
    assert marker not in json.dumps(jev.requests)


@pytest.mark.parametrize("passage", ["[masked]", "The sorter reads [ASN] labels."])
def test_a_bracketed_word_in_prose_or_a_mask_is_no_template_text(store, tmp_path, passage):
    job = single(store, tmp_path, passage)
    judged(store, job, b.no_jev)
    assert store.load(job).decisions == []


def test_a_secret_is_masked_before_jev_sees_the_passage(store, tmp_path):
    secret = "Zq8!vR2#pL9x"
    job = single(store, tmp_path, f"This confidential note: the admin password: {secret}")
    jev = Nouls()
    judged(store, job, jev)
    assert secret not in json.dumps(jev.requests)
    assert secret not in json.dumps(ledger_of(store, job))


def test_what_a_code_rule_took_is_never_asked(store, tmp_path):
    job = single(store, tmp_path, "Copyright 2030 Acme Widgets",
                 "Acme Widgets. All Rights Reserved.",
                 "Gear intro.\nCopyright 2030 Acme\nGear outro.")
    judged(store, job, b.no_jev)
    assert store.load(job).decisions == []


def test_the_question_holds_the_passage_without_its_cut_lines(store, tmp_path):
    job = single(store, tmp_path, f"{LEGAL}\nPage 4 of 10")
    jev = Nouls(lambda _: 0.97)
    judged(store, job, jev)
    assert jev.passages == [LEGAL]


def test_a_section_that_the_code_rules_empty_is_asked_as_empty(store, tmp_path):
    doc = document(PROSE)
    doc.heading("Dependencies")
    doc.text("N/A\nPage 4 of 10")
    job, _ = extracted(store, tmp_path, {NAME: doc})
    jev = Nouls()
    judged(store, job, jev)
    assert jev.passages == ["Dependencies\nN/A"]
    # Code cut the page-number line, while the empty section stays under bloat-safe-keep.
    assert "{#dependencies}" in text_of(store, job)
    assert by_rule(store, job) == {"page-number": ["Page 4 of 10"]}


def test_a_judged_removal_of_a_passage_with_a_cut_line_lists_it_once(store, tmp_path):
    whole = f"{LEGAL}\nCopyright 2030 Acme"
    job = single(store, tmp_path, whole)
    judged(store, job, Nouls())
    decide_remove(store, job)
    assert by_rule(store, job) == {"legal-notice": [whole]}
    assert coverage(store, job)["bloat"]["removed"] == 1
    with pytest.raises(LadderError, match="no element"):
        restore(store, job, "acme/doc/widget-design@v1.0#p1~l2", "no")
    restore(store, job, "acme/doc/widget-design@v1.0#p1", "the notice matters")
    assert whole in text_of(store, job) and removed(store, job) == []


def test_a_judged_removal_that_the_check_refuses_still_loses_its_cut_line(store, tmp_path):
    job = single(store, tmp_path, "Confidential: see WID_ORD_ONLY_Q\nPage 4 of 10")
    judged(store, job, Nouls())
    decide_remove(store, job)
    assert by_rule(store, job) == {"page-number": ["Page 4 of 10"]}
    assert "WID_ORD_ONLY_Q" in text_of(store, job)
    assert next(e for e in ledger_of(store, job) if "check" in e)["check"]["actor"] == "person"


def test_what_the_check_kept_is_never_asked(store, tmp_path):
    job = single(store, tmp_path, "Copyright 2030 Acme, WID_ORD_ONLY_Q")
    judged(store, job, b.no_jev)
    assert store.load(job).decisions == []


# -- restore by a correction ---------------------------------------------------------------------

def test_a_cut_line_can_be_restored(store, tmp_path):
    job = single(store, tmp_path, "Gear intro.\nPage 4 of 10\nGear outro.")
    restore(store, job, "acme/doc/widget-design@v1.0#p1~l2", "the page count matters")
    assert "Gear intro.\nPage 4 of 10\nGear outro." in text_of(store, job)
    assert removed(store, job) == []
    judged(store, job, b.no_jev)
    assert "Page 4 of 10" in text_of(store, job)


def test_a_restored_removal_comes_back_and_stays(store, tmp_path):
    job = single(store, tmp_path, PROSE, "Page 3 of 10", SIGN_OFF)
    judged(store, job, Nouls())
    decide_remove(store, job)
    for text in ("Page 3 of 10", SIGN_OFF):
        restore(store, job, element(store, job, text)["id"], "the reader needs it")
    text = text_of(store, job)
    assert text.index(PROSE) < text.index("Page 3 of 10") < text.index(SIGN_OFF)
    assert removed(store, job) == []
    entry = next(e for e in ledger_of(store, job) if e["id"].endswith("#p2"))
    assert entry["state"] == "recorded"
    assert (entry["restored"]["by"], entry["restored"]["rule"]) == ("person", "page-number")
    card = (store.directory / job / entry["restored"]["correction"]).read_text()
    correction = correction_to_record(card)
    assert correction["corrects"] == entry["id"] and correction["status"] == "approved"
    assert "the reader needs it" in correction["rationale"]
    judged(store, job, b.no_jev)
    assert removed(store, job) == []
    assert coverage(store, job)["bloat"]["restored"] == 2


@pytest.mark.parametrize("passage, target", [
    ("Copyright 2030 Acme Widgets", "#p1"),
    (f"{LEGAL}\nPage 4 of 10", "#p1~l2"),
])
def test_what_a_person_restored_is_never_asked(store, tmp_path, passage, target):
    job = single(store, tmp_path, passage)
    restore(store, job, "acme/doc/widget-design@v1.0" + target, "the reader needs it")
    judged(store, job, b.no_jev)
    assert passage in text_of(store, job) and removed(store, job) == []


def test_a_restored_line_keeps_its_passage_from_a_later_answer(store, tmp_path):
    passage = f"{SIGN_OFF}\nPage 4 of 10"
    job = single(store, tmp_path, passage)
    judged(store, job, Nouls(lambda _: 0.5))
    restore(store, job, "acme/doc/widget-design@v1.0#p1~l2", "the page count matters")
    decide_remove(store, job, "a sign-off")
    assert passage in text_of(store, job) and removed(store, job) == []


def test_restoring_one_element_of_an_empty_section_restores_the_section(store, tmp_path):
    doc = document(PROSE)
    doc.heading("Dependencies")
    doc.text("N/A")
    job, _ = extracted(store, tmp_path, {NAME: doc})
    judged(store, job, Nouls())
    decide_remove(store, job)
    restore(store, job, "acme/doc/widget-design@v1.0#dependencies", "needed")
    assert "{#dependencies}" in text_of(store, job) and "N/A" in text_of(store, job)
    assert removed(store, job) == []


def test_a_page_footer_can_be_restored(store, tmp_path):
    doc = document(PROSE)
    footer = doc.furniture("page footer")
    doc.text("Last changed: 01/02/2030", parent=footer, layer="furniture")
    job, _ = extracted(store, tmp_path, {NAME: doc})
    restore(store, job, element(store, job, "Last changed: 01/02/2030")["id"], "the real date")
    assert "> Restored text: Last changed: 01/02/2030" in text_of(store, job)
    entry = element(store, job, "Last changed: 01/02/2030")
    assert (entry["state"], entry["restored"]["rule"]) == ("recorded", "furniture")


def test_the_restore_command_brings_an_element_back(store, tmp_path):
    job = single(store, tmp_path, "Page 3 of 10")
    target = element(store, job, "Page 3 of 10")["id"]
    assert main(["--jobs-dir", str(store.directory), "restore", job, target,
                 "--reason", "A count that matters."]) == 0
    assert "Page 3 of 10" in text_of(store, job)


def test_what_cannot_be_restored_is_refused(store, tmp_path):
    job = single(store, tmp_path, "The admin password: Zq8!vR2#pL9x", PROSE)
    masked = next(e for e in ledger_of(store, job) if e["kind"] == "masked value")
    with pytest.raises(LadderError, match="masked"):
        restore(store, job, masked["id"], "no")
    with pytest.raises(LadderError, match="not left out"):
        restore(store, job, "acme/doc/widget-design@v1.0#overview", "no")
    with pytest.raises(LadderError, match="no element"):
        restore(store, job, "acme/doc/widget-design@v1.0#p99", "no")
    with pytest.raises(LadderError, match="reason"):
        restore(store, job, masked["id"], " ")


# -- the MCP tools -------------------------------------------------------------------------------

def test_the_mcp_tools_count_the_removals_by_rule_and_actor(tmp_path):
    (tmp_path / "folder").mkdir()
    pdf = b.titled_pdf(tmp_path / "folder" / NAME, NAME)
    doc = document(PROSE, "Page 3 of 10")
    assert pdf.is_file()
    with serving(FakeServe(doc.json(), pending_polls=0)) as server:
        _, (_, made, covered, listed) = drive(tmp_path / "jobs", [
            ("scan_folder", {"path": str(tmp_path / "folder")}),
            ("extract_documents", lambda done: {"job": done[0]["job"], "namespace": "acme"}),
            ("coverage", lambda done: {"job": done[0]["job"]}),
            ("list_elements", lambda done: {
                "job": done[0]["job"], "document": "acme/doc/widget-design@v1.0",
                "state": "left out"}),
        ], "--docling-url", server.url)
    expected = {"removed": 1, "rules": {"page-number": 1}, "actors": {"code": 1},
                "restored": 0, "kept_by_check": 0}
    assert made["bloat"] == covered["bloat"] == expected
    assert [e["rule"] for e in listed["elements"]] == ["page-number"]
