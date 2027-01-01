"""Secrets leave the text of a record, of an excerpt and of a refusal. Every value is invented."""
import json
from collections import Counter
from pathlib import Path

import pytest

from hive.apispec import mask
from hive.ingest import queues
from hive.ingest.docling import DoclingReader, DoclingServe, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.document.probe import Probe, probe
from hive.ingest.document.record import build
from hive.ingest.document.tracked import mark
from hive.ingest.extraction import list_elements
from hive.ingest.jobs import JobStore
from hive.ingest.routing import decide
from hive.ingest.scan import scan_folder
from hive.ingest.summary import coverage
from tests.ingest import builders as b
from tests.ingest import docxbuild as w
from tests.ingest.doclingjson import Doc
from tests.ingest.docxread import read
from tests.ingest.fake_docling import FakeServe, serving

BASE = "acme/doc/widget-design@v1.0"
# Invented secrets.
PW = "Wq7#vTn4pLz"
WORD = "marmalade"
TOKEN = "q7ZxVj2KwPm9LrNtBc4YhGf8DsA1"
FOOTER = "Zk8#mQ2wRt"
SECRETS = (PW, WORD, TOKEN, FOOTER)


def design() -> Doc:
    doc = Doc()
    footer = doc.furniture("page footer")
    doc.text(f"Support password: {FOOTER}", parent=footer, layer="furniture")
    doc.heading("Access to the test system")
    doc.text("The host is db.widget.invalid and the user is robot.")
    doc.text(f"Log in with robot / {PW} before the first run.")
    doc.text("Admin password:")
    doc.text(f"{PW}x9")
    doc.heading(f"Password: {PW}1", level=2)
    doc.table([["Environment", "User", "Password"], ["PROD", "robot", WORD]])
    doc.table([["Setting", "Value"], ["API Key", TOKEN], ["Topic", "WID_ORD_GEAR_Q"]])
    doc.picture(caption=f"Login screen, password: {PW}2")
    doc.text(f"Call it again with {TOKEN} when it fails.")
    return doc


def everything(record) -> str:
    return json.dumps([record.markdown, record.sections, record.tables, record.rows,
                       record.figures, record.elements, record.document], ensure_ascii=False)


def test_no_secret_reaches_any_part_of_a_record_and_the_facts_stay():
    record = build(design().json(), BASE, "docx", None)
    held = everything(record)
    for secret in (*SECRETS, f"{PW}x9", f"{PW}1", f"{PW}2"):
        assert secret not in held, secret
    for fact in ("db.widget.invalid", "the user is robot", "Log in with robot / [masked]",
                 "WID_ORD_GEAR_Q", "| PROD | robot | [masked] |", "| API Key | [masked] |",
                 "Call it again with [masked] when it fails."):
        assert fact in record.markdown, fact
    assert record.rows[0]["fields"] == {
        "Environment": "PROD", "User": "robot", "Password": "[masked]"}
    assert record.figures[0]["caption"] == "Login screen, password: [masked]"
    assert [s["id"] for s in record.sections] == [
        "access-to-the-test-system", "password-masked"]
    assert record.document["tables"][0]["data"]["grid"][1][2]["text"] == "[masked]"


def test_the_label_of_a_mask_never_holds_a_masked_value():
    doc = Doc()
    doc.text(f"Password: {WORD} Token: {TOKEN}")
    doc.text(f"Support password: {PW}")
    doc.text(f"Token (was {PW}): {TOKEN}x9")
    doc.table([["Environment", f"Password (was {PW})"], ["PROD", FOOTER]])
    record = build(doc.json(), BASE, "docx", None)
    labels = [e["label"] for e in record.elements if e["kind"] == "masked value"]
    assert labels and not [label for label in labels if any(s in label for s in SECRETS)]


def test_each_mask_is_a_left_out_entry_with_its_place_label_and_detector():
    record = build(design().json(), BASE, "docx", None)
    masks = [e for e in record.elements if e["kind"] == "masked value"]
    ids = {e["id"] for e in record.elements}
    for entry in masks:
        assert (entry["state"], entry["actor"], entry["record"]) == ("left out", "code", BASE)
        assert entry["id"].startswith(f"{BASE}#mask-")
        assert entry["location"] in ids and entry["field"]
        assert entry["label"] and entry["detector"]
        assert not any(secret in json.dumps(entry) for secret in SECRETS)
    placed = {(e["location"].partition("#")[2], e["field"], e["detector"]) for e in masks}
    assert placed == {
        ("left-1", "text", mask.LABELLED),
        ("p2", "text", mask.LOGIN_NOTE),
        ("p4", "text", mask.LABELLED),
        ("password-masked", "title", mask.LABELLED),
        ("t1.r1", "column 3", mask.LABELLED),
        ("t2.r1", "column 2", mask.LABELLED),
        ("fig01", "caption", mask.LABELLED),
        ("p5", "text", mask.COPY),
    }
    assert len(masks) == 8


def test_a_value_that_the_record_text_does_not_show_is_still_masked_and_listed():
    doc = Doc()
    text = doc.text("Plain words.")
    text["orig"] = f"password: {PW}"
    record = build(doc.json(), BASE, "docx", None)
    assert PW not in everything(record)
    (entry,) = [e for e in record.elements if e["kind"] == "masked value"]
    assert entry["location"] == "docling.json/texts/0/orig"


def test_a_record_without_a_secret_keeps_the_document_as_the_reader_returned_it():
    doc = Doc()
    doc.heading("Purpose")
    doc.text("The password is rotated every month. Password: ask the service desk.")
    doc.table([["Field", "Type"], ["Password", "String"]])
    record = build(doc.json(), BASE, "docx", None)
    assert record.document == doc.json()
    assert [e for e in record.elements if e["kind"] == "masked value"] == []


SOURCE = f"""# Access

| User | Password |
|---|---|
| robot | {WORD} |

Admin password: {PW}

A line that the reader loses: login robot / {PW}Z and {WORD}.
"""


def read_source() -> Doc:
    doc = Doc()
    doc.heading("Access")
    doc.table([["User", "Password"], ["robot", WORD]])
    doc.text(f"Admin password: {PW}")
    return doc


def test_the_check_against_the_source_finds_masked_text_and_masks_what_it_quotes():
    counted: Probe = probe(SOURCE.encode(), "markdown")
    record = build(read_source().json(), BASE, "markdown", counted)
    (gap,) = [e for e in record.elements if e["state"] == "gap"]
    assert gap["text"] == "A line that the reader loses: login robot / [masked] and [masked]."
    assert record.checked["table rows"] == [2, 2] and record.checked["paragraphs"] == [2, 3]
    assert not any(secret in everything(record) for secret in (PW, WORD))


# -- on disk and through the tools ---------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


def written(store) -> str:
    return "".join(p.read_text(errors="replace")
                   for p in Path(store.directory).rglob("*") if p.is_file())


def test_the_records_of_a_job_and_the_replies_of_the_tools_hold_no_secret(store, tmp_path):
    b.write(tmp_path / "folder" / "access.md", SOURCE)
    job = scan_folder(tmp_path / "folder", store)["job"]
    with serving(FakeServe(read_source().json(), pending_polls=0)) as server:
        summary = extract_documents(
            store, job, DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None)))
    (row,) = summary["documents"]["listed"]
    page = list_elements(store, job, row["document"], limit=100)
    replies = json.dumps([summary, page, coverage(store, job)])
    for secret in (PW, WORD):
        assert secret not in replies and secret not in written(store)
    masks = Counter(e["detector"] for e in page["elements"] if e["kind"] == "masked value")
    assert summary["masked"] == dict(masks) == coverage(store, job)["documents"]["masked"]
    assert sum(masks.values()) >= 3


def test_jev_and_claude_see_an_excerpt_with_its_secrets_masked(store, tmp_path):
    root = tmp_path / "folder"
    b.write(root / "plan.csv", "Step,How to do it,Owner\n"
                               f"1,Log in with robot / {PW} first,Ana\n"
                               f"2,Use {TOKEN} for the token call,Ben\n")
    jev = b.FakeJev(lambda state: ("table", 0.5))
    job = scan_folder(root, store)["job"]
    decide(store, job, jev)
    asked = json.dumps([state for state, _ in jev.asked])
    waiting = json.dumps(queues.pending(store, job))
    for secret in (PW, TOKEN):
        assert secret not in asked and secret not in waiting and secret not in written(store)
    assert "Log in with robot / [masked] first" in asked and "Owner" in asked
    (decision,) = store.load(job).decisions
    (step,) = [s for s in decision.steps if s["outcome"] == "masked"]
    assert step["actor"] == "code"
    assert [(m["state"], m["actor"], m["location"], m["detector"]) for m in step["masked"]] == [
        ("left out", "code", "sheet 1 row 2 column 2", mask.LOGIN_NOTE),
        ("left out", "code", "sheet 1 row 3 column 2", mask.NEAR_WORD)]


def test_a_line_excerpt_is_masked_before_it_is_cut(store, tmp_path):
    root = tmp_path / "folder"
    b.write(root / "run.xml", f"<run>\n<note>{'x' * 180} token {TOKEN}</note>\n</run>\n")
    jev = b.FakeJev(lambda state: ("xml-schema", 0.5))
    job = scan_folder(root, store)["job"]
    decide(store, job, jev)
    assert jev.asked and TOKEN[:12] not in json.dumps([state for state, _ in jev.asked])


def test_a_reported_check_is_masked_before_the_queue_shows_it(store, tmp_path):
    b.write(tmp_path / "folder" / "a.md", "# A\n")
    job = scan_folder(tmp_path / "folder", store)["job"]
    queues.report_failed_check(store, job, "a.md", "labels", [f"label says password: {PW}"])
    queued = json.dumps(queues.person_queue(store, job))
    assert PW not in queued and PW not in written(store)


# -- tracked changes of a Word file --------------------------------------------------------------

# Invented secrets. The parts of a split one are what the marks of the changes cut it into.
INSERTED, DELETED, PLAIN = "Hv3#kPq9sWd", "Rt5!mNx2bQj", "marmalade"
OLD, NEW = "Jd6#oLw3ePa", "Uy2$cFn8iZo"
ACCEPTED_ONLY = ("Gx7#", "qLm", "4vTz")  # one value with the insertion
ORIGINAL_ONLY = ("Bn8!", "rKe", "7wYc")  # one value with the deletion
TITLE, CELL_OLD, CELL_NEW, FOOT = "Zq1#hTm8vRs", "walrus", "pelican", "Fk2#xLp7dGu"
TRACKED = (INSERTED, DELETED, PLAIN, OLD, NEW, *ACCEPTED_ONLY, *ORIGINAL_ONLY, TITLE, CELL_OLD,
           CELL_NEW, FOOT)


def changed_design() -> tuple[str, str]:
    """(body, footer) of a Word file in which every secret meets a tracked change."""
    first, middle, last = ACCEPTED_ONLY
    start, gone, end = ORIGINAL_ONLY
    body = "".join([
        w.p("Access", style="Heading1"),
        w.p("Admin password: ", w.change("ins", 1, INSERTED)),
        w.p("Log in with robot / ", w.change("del", 2, DELETED), " on db.widget.invalid."),
        w.p("Support password: ", w.change("del", 3, PLAIN)),
        w.p("Root password: ", w.change("del", 4, OLD), w.change("ins", 5, NEW)),
        w.p(f"Batch password: {first}", w.change("ins", 6, middle), last),
        w.p(f"Queue password: {start}", w.change("del", 7, gone), end),
        w.p("Password: ", w.change("ins", 8, TITLE), style="Heading2"),
        w.table([["User", "Password"],
                 ["robot", w.p(w.change("del", 9, CELL_OLD), w.change("ins", 10, CELL_NEW))]]),
    ])
    return body, w.p("Footer password: ", w.change("del", 11, FOOT))


def test_no_secret_of_a_tracked_change_reaches_a_record_or_a_reply(store, tmp_path):
    body, footer = changed_design()
    w.docx(tmp_path / "folder" / "Access v1.0.docx", body, footer=footer)
    job = scan_folder(tmp_path / "folder", store)["job"]
    with serving(FakeServe(read, pending_polls=0)) as server:
        summary = extract_documents(
            store, job, DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None)))
    (row,) = summary["documents"]["listed"]
    page = list_elements(store, job, row["document"], limit=100)
    held = written(store) + json.dumps([summary, page, coverage(store, job)], ensure_ascii=False)
    for secret in TRACKED:
        assert secret not in held, secret
    # A masked value is no gap, and every change is still found where it stands.
    assert summary["gaps"]["count"] == 0
    assert summary["tracked_changes"] == {
        "inserted": 5, "deleted": 5, "moved from": 0, "moved to": 0}
    out = store.directory / job / row["directory"]
    text = (out / "text.md").read_text(encoding="utf-8")
    for shown in ("Admin password: {++[masked]++}",
                  "Log in with robot / {--[masked]--} on db.widget.invalid.",
                  "Support password: {--[masked]--}",
                  "Root password: {--[masked]--}{++[masked]++}",
                  "Batch password: [masked]{++[masked]++}[masked]",
                  "Queue password: [masked]{--[masked]--}[masked]",
                  "Password: {++[masked]++} {#password-masked}",
                  "| robot | {--[masked]--}{++[masked]++} |"):
        assert shown in text, shown
    elements = [json.loads(line) for line in
                (out / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
    changes = [e for e in elements if e["kind"] == "tracked change"]
    assert [c["author"] for c in changes] == ["Ada"] * 11
    assert all("[masked]" in c["text"] for c in changes)
    masks = [e for e in elements if e["kind"] == "masked value"]
    for entry in masks:
        assert (entry["state"], entry["actor"]) == ("left out", "code")
        assert entry["location"] and entry["field"] and entry["label"] and entry["detector"]
    # Every change that holds a secret, or a part of one, says so in the ledger.
    assert {c["id"] for c in changes} <= {e["location"] for e in masks}


def recorded(tmp_path, body, damage):
    source = w.docx(tmp_path / "w.docx", body).read_bytes()
    marked = mark(source)
    document = read(marked.data)
    damage(document)
    return build(document, BASE, "docx", probe(source, "docx"), (), marked.tracked)


@pytest.mark.parametrize(("content", "parts"), [
    (("Support password: ", w.change("del", 1, PLAIN)), (PLAIN,)),
    ((f"Batch password: {ACCEPTED_ONLY[0]}", w.change("ins", 1, ACCEPTED_ONLY[1]),
      ACCEPTED_ONLY[2]), ACCEPTED_ONLY),
    ((f"Queue password: {ORIGINAL_ONLY[0]}", w.change("del", 1, ORIGINAL_ONLY[1]),
      ORIGINAL_ONLY[2]), ORIGINAL_ONLY),
])
def test_the_gap_of_a_change_that_the_reader_loses_quotes_no_secret(tmp_path, content, parts):
    def damage(document):
        document["texts"][1]["text"] = ""

    record = recorded(tmp_path, w.p("One.") + w.p(*content), damage)
    (lost,) = [e for e in record.elements
               if e["kind"] == "tracked change" and e["state"] == "gap"]
    assert "[masked]" in lost["text"]
    assert any(e["state"] == "gap" and e["kind"] == "paragraph" for e in record.elements)
    for part in parts:
        assert part not in everything(record), part
