"""The diagram run over a scanned job: detection, deduplication, the judgments of the ladder,
transcription and its label check, and the records. Every file here is invented; Docling and
Jev are fakes."""
import hashlib
import json
import zipfile
from pathlib import Path

import pytest
import yaml

from hive.gen.systemone import SystemOnePermanent, json_bytes
from hive.ingest import queues
from hive.ingest.bloat.restore import restore
from hive.ingest.diagram.extract import extract_diagrams, list_diagram_elements
from hive.ingest.diagram.state import DiagramState
from hive.ingest.diagram.transcribe import (
    TranscriptionError,
    pending_pictures,
    transcribe_pictures,
)
from hive.ingest.docling import ConverterUnavailable, DoclingReader, DoclingServe, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.excerpt import STATE_BYTES
from hive.ingest.extraction import list_elements
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import LadderStopped
from hive.ingest.routing import decide
from hive.ingest.scan import scan_folder
from hive.ingest.summary import coverage
from tests.ingest import builders as b
from tests.ingest import docxbuild as w
from tests.ingest import metabuild as m
from tests.ingest import pictures as p
from tests.ingest import secrets as s
from tests.ingest import slidebuild as sl
from tests.ingest import visiobuild as v
from tests.ingest.doclingjson import Doc
from tests.ingest.fake_docling import FakeServe, serving
from tests.ingest.test_bloat import SIGN_OFF, Nouls

# A drawing of a flow, a screenshot and an icon: told apart here by their colours.
FLOW = p.image((250, 250, 250), (600, 300))
SCREEN = p.image((10, 20, 30), (640, 400))
ICON = p.image((90, 0, 0), (24, 24))
LOGO = p.image((0, 0, 90), (200, 90))
CONTEXT = "The planner sends widget orders to the broker, as the picture shows."
# What OCR reads in each picture.
OCR = {FLOW: ["Order Planner", "Warehouse Broker", "orders"], SCREEN: ["Widget screen", "Save"]}


class World:
    """The documents that the fake Docling returns for the files of a test."""

    def __init__(self):
        self.documents: dict[bytes, dict] = {}

    def __call__(self, data: bytes) -> dict:
        if data in self.documents:
            return self.documents[data]
        doc = Doc()
        for text in OCR.get(data, ()):
            doc.text(text)
        return doc.json()

    def word(self, path: Path, media: dict[str, bytes], text: str = CONTEXT,
             classes: dict[str, tuple[str, float]] | None = None) -> Path:
        body = w.p("Landscape", style="Heading1") + w.p(text) + "".join(
            w.p(w.blip(rid)) for rid in media)
        data = w.docx(path, body, media=media).read_bytes()
        doc = Doc()
        doc.heading("Landscape")
        doc.text(text)
        for rid, content in media.items():
            doc.picture(content, (600, 300), kind=(classes or {}).get(rid))
        self.documents[data] = doc.json()
        return path


@pytest.fixture
def world():
    return World()


@pytest.fixture
def fake(world):
    with serving(FakeServe(world, pending_polls=0)) as server:
        yield server


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "jobs")


@pytest.fixture
def root(tmp_path):
    return tmp_path / "folder"


def reader(server) -> DoclingReader:
    return DoclingReader(DoclingServe(server.url), LocalDocling(version=lambda: None))


def run(store, root, fake, **more) -> tuple[str, dict]:
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader(fake), namespace="acme")
    return job, extract_diagrams(store, job, **more)


def records(store, job) -> dict[str, dict]:
    found = (store.directory / job / "diagrams" / "records").glob("*.yaml")
    loaded = [yaml.safe_load(f.read_text()) for f in found]
    return {r["id"] + "@" + r["version"]: r for r in loaded}


def elements(store, job, **wanted):
    page = list_diagram_elements(store, job, limit=100)
    return [e for e in page["elements"] if all(e.get(k) == v for k, v in wanted.items())]


def never_jev():
    raise AssertionError("this test must not reach Jev")


def says(choice: str, probability: float = 0.97):
    return b.BatchJev(lambda question, state: (choice, probability))


def judge(picture: str, edge: str = "silent"):
    """A Jev that gives one answer about pictures and another about edges."""
    def reply(question, state):
        return (picture if "decoration" in question["criteria"] else edge), 0.97
    return b.BatchJev(reply)


def flow_transcription(picture: str, **more) -> dict:
    return {"id": picture, "kind": "diagram", "reason": "two boxes and an arrow",
            "nodes": [{"id": "a", "label": "Order Planner"},
                      {"id": "b", "label": "Warehouse Broker"}],
            "edges": [{"from": "a", "to": "b", "label": "orders"}], **more}


def the_picture(store, job) -> str:
    (item,) = pending_pictures(store, job)["pictures"]
    return item["id"]


# -- drawings -----------------------------------------------------------------------------------

def drawings(root):
    sl.deck(root / "Widget Interfaces v1.0.pptx", [sl.interfaces()])
    v.vsdx(root / "Add Widget.vsdx", [v.page(
        v.shape(1, v.at(1, 5), "Receive widget") + v.shape(2, v.at(4, 5), "Check widget")
        + v.shape(3, v.line((1.5, 5), (3.5, 5))),
        v.glue(3, "Begin", 1) + v.glue(3, "End", 2))])
    b.write(root / "map.emf", m.emf(m.font(1, 20), m.text(100, 50, "Planner"),
                                    m.text(500, 250, "Broker")))


def test_visio_slides_and_metafiles_become_diagram_records(store, root, fake):
    drawings(root)
    job, summary = run(store, root, fake)
    found = records(store, job)
    deck = found["acme/diagram/widget-interfaces@v1.0"]
    assert [(n["id"], n["label"]) for n in deck["nodes"]] == [
        ("n3", "Planner"), ("n4", "Broker"), ("n5", "Warehouse")]
    assert [(e["id"], e["from"], e["to"], e["derivation"]) for e in deck["edges"]] == [
        ("e6", "n3", "n4", "geometric"), ("e7", "n4", "n5", "geometric"),
        ("e10", "n5", "n4", "geometric"), ("e11", "n4", "n3", "geometric")]
    assert deck["edges"][0]["label"] == "Orders" and deck["edges"][0]["review"]["state"] == (
        "unchecked")
    assert deck["shapes"] == {"recorded": 12, "left out": 0, "gap": 0}
    assert deck["mermaid"].startswith("flowchart LR") and '-->|"Orders"|' in deck["mermaid"]
    visio = next(r for key, r in found.items() if key.startswith("acme/diagram/add-widget@"))
    assert [(e["derivation"], e["review"]["state"]) for e in visio["edges"]] == [
        ("exact", "not needed")]
    metafile = next(r for r in found.values() if r["derivation"] == "labels-only")
    assert [n["text"] for n in metafile["labels"]] == ["Planner", "Broker"]
    assert metafile["edges"] == []
    (unread,) = elements(store, job, kind="edges")
    assert unread["state"] == "gap" and "labels only" in unread["reason"]
    assert summary["drawings"]["count"] == 3
    assert coverage(store, job)["diagrams"]["edges"] == {
        "exact": 1, "geometric": 4, "labels-only": 0, "transcribed": 0}
    assert len(elements(store, job, kind="shape")) == 15


def test_the_mermaid_of_a_record_reads_as_it_is_drawn(store, root, fake):
    drawings(root)
    job, _ = run(store, root, fake)
    written = store.directory / job / "diagrams" / "records" / "widget-interfaces@v1.0.yaml"
    assert 'mermaid: |\n  flowchart LR\n    N1["Planner"]' in written.read_text()


def test_a_second_run_reads_nothing_again(store, root, fake):
    drawings(root)
    job, first = run(store, root, fake)
    again = extract_diagrams(store, job)
    assert (first["read"], again["read"], again["already_read"]) == (3, 0, 3)


def test_the_summary_is_ids_and_counts_and_never_the_drawing(store, root, fake):
    drawings(root)
    _, summary = run(store, root, fake)
    text = json.dumps(summary)
    assert "Order lines" not in text and "base64" not in text


def test_formats_with_no_reader_are_listed_as_gaps(store, root, fake):
    b.write(root / "process.bpmn", '<?xml version="1.0"?><definitions xmlns='
            '"http://www.omg.org/spec/BPMN/20100524/MODEL"/>')
    job, summary = run(store, root, fake)
    (gap,) = elements(store, job, state="gap")
    assert "no reader for bpmn" in gap["reason"]
    assert summary["gaps"]["count"] == 1


def test_a_broken_drawing_is_unhandled_and_retried(store, root, fake):
    b.office(root / "broken.vsdx", "vsdx")
    job, summary = run(store, root, fake)
    assert summary["failed"]["count"] == 1
    (entry,) = store.load(job).entries
    assert (entry["state"], entry["handler"]) == ("unhandled", "catch-all")
    assert entry["reason"].startswith("diagram extraction failed: ")
    assert extract_diagrams(store, job)["failed"]["count"] == 1


def test_a_file_that_became_a_credential_is_excluded_and_not_read(store, root, fake):
    drawings(root)
    job = scan_folder(root, store)["job"]
    b.write(root / "map.emf", s.pem())
    summary = extract_diagrams(store, job)
    assert summary["credentials"]["files"] == [{"path": "map.emf", "kind": "private key block"}]
    assert fake.received == []


# -- secrets inside the text of drawings and pictures -------------------------------------------

# Invented secrets: three that read like tokens, and a plain word that only a table column marks.
TYPED, LOGIN, NOTED, PLAIN = "Wq7#vTn4pLz", "Zk8#mQ2wRt", "Hx3#bNv9cQs", "marmalade"


def written(store, *replies) -> str:
    """Every text that the jobs directory keeps, and every reply given."""
    files = [f.read_text(encoding="utf-8", errors="replace")
             for f in store.directory.rglob("*") if f.is_file() and "pictures" != f.parent.name]
    return "\n".join([*files, *(json.dumps(reply) for reply in replies)])


def test_no_secret_of_a_drawing_reaches_a_record_a_judge_or_a_reply(store, root, fake):
    logins = sl.table(20, (5, 72, 60, 3), [["User", "Password"], ["robot", PLAIN]])
    sl.deck(root / "Widget Interfaces v1.0.pptx", [
        sl.interfaces() + sl.text(30, (70, 72, 60, 3), f"Log in with robot / {TYPED}") + logins,
        logins])
    v.vsdx(root / "Add Widget.vsdx", [v.page(
        v.shape(1, v.at(1, 5), f"Admin password: {LOGIN}") + v.shape(2, v.at(4, 5), "Check widget")
        + v.shape(3, v.line((1.5, 5), (3.5, 5))),
        v.glue(3, "Begin", 1) + v.glue(3, "End", 2))])
    b.write(root / "map.emf", m.emf(m.font(1, 20), m.text(100, 50, f"Password: {NOTED}")))
    job, summary = run(store, root, fake)
    jev = says("silent")
    decided = decide(store, job, jev)
    waiting = queues.pending(store, job, 20)
    queues.answer(store, job, [
        {"id": d["id"], "choice": "holds", "reason": f"the password: {TYPED}"}
        for d in waiting["decisions"]])
    held = written(store, summary, decided, waiting, elements(store, job),
                   queues.person_queue(store, job), [state for state, _ in jev.asked])
    for secret in (TYPED, LOGIN, NOTED, PLAIN):
        assert secret not in held, secret
    visio = next(r for key, r in records(store, job).items() if "add-widget" in key)
    assert [n["label"] for n in visio["nodes"]] == ["Admin password: [masked]", "Check widget"]
    assert "Admin password: [masked]" in visio["mermaid"]
    masked = elements(store, job, kind="masked value")
    assert {Path(e["path"]).suffix for e in masked} == {".pptx", ".vsdx", ".emf"}
    assert all((e["state"], e["actor"]) == ("left out", "code") and e["detector"] and e["location"]
               for e in masked)


def test_no_secret_that_claude_or_ocr_reads_in_a_picture_is_kept(store, root, fake, world):
    line = f"Log in with robot / {TYPED}"
    seen = Doc()
    for text in (*OCR[FLOW], line, f"Admin password: {LOGIN}"):
        seen.text(text)
    world.documents[FLOW] = seen.json()
    job, _ = transcribed(store, root, fake, world, reason=f"it shows the password: {LOGIN}",
                         nodes=[{"id": "a", "label": line}, {"id": "b", "label": LOGIN}],
                         edges=[{"from": "a", "to": "b", "label": "orders"}])
    # Both labels are in the picture, so no check fails.
    assert queues.person_queue(store, job)["count"] == 0
    jev = says("holds")
    decide(store, job, jev)
    waiting = queues.pending(store, job, 20)
    queues.answer(store, job, [{"id": d["id"], "choice": "holds", "reason": "it is there"}
                               for d in waiting["decisions"]])
    record = picture_record(store, job)
    assert [n["label"] for n in record["nodes"]] == ["Log in with robot / [masked]", "[masked]"]
    held = written(store, waiting, elements(store, job), [state for state, _ in jev.asked])
    assert TYPED not in held and LOGIN not in held
    assert elements(store, job, kind="masked value")


# -- geometric edges on the ladder --------------------------------------------------------------

def deck_job(store, root, fake) -> str:
    sl.deck(root / "Widget Interfaces v1.0.pptx", [sl.interfaces()])
    return run(store, root, fake)[0]


def reviews(store, job):
    record = records(store, job)["acme/diagram/widget-interfaces@v1.0"]
    return [(e["review"]["state"], e["review"].get("actor")) for e in record["edges"]]


def test_jev_confirms_geometric_edges_in_one_request(store, root, fake):
    job = deck_job(store, root, fake)
    jev = says("holds")
    summary = decide(store, job, jev)
    assert len(jev.asked) == 1 and len(jev.asked[0][1]) == 4
    assert reviews(store, job) == [("confirmed", "jev")] * 4
    assert summary["run"]["jev_asked"] == 4
    decide(store, job, never_jev)


def test_a_person_sees_a_geometric_edge_only_when_jev_and_claude_disagree(store, root, fake):
    job = deck_job(store, root, fake)
    decide(store, job, b.BatchJev(
        lambda q, state: ("holds" if "Planner -> Broker" in q["instructions"] else "silent", 0.85)))
    waiting = queues.pending(store, job, 10)["decisions"]
    assert [d["kind"] for d in waiting] == ["edge"] * 4
    assert waiting[0]["path"].endswith("Widget Interfaces v1.0.pptx")
    queues.answer(store, job, [
        {"id": d["id"], "choice": "wrong" if number == 0 else "holds", "reason": "on the slide"}
        for number, d in enumerate(waiting)])
    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "disagreement" and item["options"] == ["holds", "wrong"]
    assert reviews(store, job)[0] == ("waiting-person", None)
    assert reviews(store, job)[1:] == [("confirmed", "claude")] * 3
    queues.settle(store, job, item["id"], "wrong", "the arrow is a legend")
    assert reviews(store, job)[0] == ("rejected", "person")
    record = records(store, job)["acme/diagram/widget-interfaces@v1.0"]
    assert record["mermaid"].count("-->") == 3
    (left,) = elements(store, job, state="left out", kind="shape")
    assert left["actor"] == "person"


def test_evidence_that_reads_like_credentials_never_reaches_jev(store, root, fake):
    sl.deck(root / "Widget Interfaces v1.0.pptx", [
        sl.interfaces() + sl.text(30, (5, 72, 60, 3), "password = Zx81-hunter22")])
    job, _ = run(store, root, fake)
    decide(store, job, never_jev)
    assert queues.pending(store, job, 10)["count"] == 0
    assert queues.person_queue(store, job)["count"] == 0
    assert reviews(store, job) == [("rejected", "code")] * 4
    kept = (store.directory / job / "decisions.jsonl").read_text(encoding="ascii")
    assert "hunter22" not in kept


# -- pictures -----------------------------------------------------------------------------------

def test_every_copy_of_a_picture_is_one_picture_and_one_decision(store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    world.word(root / "Widget Plan v1.0.docx", {"rId1": FLOW}, text="Another text.")
    b.write(root / "flow.png", FLOW)
    job, summary = run(store, root, fake)
    assert (summary["pictures"]["unique"], summary["pictures"]["places"]) == (1, 3)
    assert summary["pictures"]["waiting"]["decide"] == 1
    jev = judge("content")
    decide(store, job, jev)
    assert len(jev.asked) == 1
    (item,) = pending_pictures(store, job)["pictures"]
    assert item["places"]["count"] == 3
    assert Path(item["view"]).read_bytes() == FLOW
    assert CONTEXT in json.dumps(item) and "base64" not in json.dumps(item)


@pytest.mark.parametrize(("media", "classes", "why"), [
    (ICON, None, "too small"),
    (LOGO, {"rId1": ("logo", 0.99)}, "classes it as logo"),
])
def test_code_leaves_out_what_is_plainly_decoration(store, root, fake, world, media, classes, why):
    world.word(root / "Widget Design v1.0.docx", {"rId1": media}, classes=classes)
    job, summary = run(store, root, fake)
    assert summary["pictures"]["outcomes"] == {"decoration": 1}
    decide(store, job, never_jev)
    (figure,) = list_elements(store, job, "acme/doc/widget-design@v1.0", "left out")["elements"]
    assert (figure["kind"], figure["actor"]) == ("figure", "code") and why in figure["reason"]


def test_a_picture_of_a_page_header_is_decoration_wherever_it_is(store, root, fake, world):
    path = root / "Widget Design v1.0.docx"
    world.word(path, {"rId1": LOGO})
    # The same picture in the header of a second file.
    other = w.docx(root / "Widget Plan v1.0.docx", w.p("Plan."), header=w.p(w.blip("rIdH")),
                   header_media={"rIdH": LOGO})
    doc = Doc()
    doc.text("Plan.")
    world.documents[other.read_bytes()] = doc.json()
    _, summary = run(store, root, fake)
    assert summary["pictures"]["outcomes"] == {"decoration": 1}


@pytest.mark.parametrize("answer", ["decoration", "content"])
def test_jev_judges_a_picture_from_the_text_around_it(store, root, fake, world, answer):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    job, _ = run(store, root, fake)
    jev = judge(answer)
    decide(store, job, jev)
    ((state, questions),) = jev.asked
    assert CONTEXT in json.dumps(state)
    (question,) = questions.values()
    assert sorted(question["criteria"]) == ["content", "decoration", "silent"]
    waiting = pending_pictures(store, job)["pictures"]
    figures = list_elements(store, job, "acme/doc/widget-design@v1.0")["elements"]
    (figure,) = [e for e in figures if e["kind"] == "figure"]
    if answer == "decoration":
        assert waiting == []
        assert (figure["state"], figure["actor"]) == ("left out", "jev")
    else:
        assert len(waiting) == 1 and figure["state"] == "gap"
        assert "transcription" in figure["reason"]


def test_a_picture_jev_cannot_judge_waits_for_claude_and_not_in_the_other_queue(
        store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    job, _ = run(store, root, fake)
    decide(store, job, judge("silent"))
    assert queues.pending(store, job)["count"] == 0
    assert len(pending_pictures(store, job)["pictures"]) == 1


def transcribed(store, root, fake, world, jev_picture="content", **changes) -> tuple[str, str]:
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    job, _ = run(store, root, fake)
    decide(store, job, judge(jev_picture))
    picture = the_picture(store, job)
    transcribe_pictures(store, job, reader(fake), [flow_transcription(picture, **changes)])
    return job, picture


def without_second_look(store, job) -> None:
    """Claude's second look at a failed label check confirms nothing: a person gets the check."""
    (waiting,) = queues.pending(store, job)["decisions"]
    queues.answer(store, job, [{
        "id": waiting["id"], "choice": "unconfirmed", "reason": "not on the picture"}])


def legacy_disagreement(store, job, kind: str, claude_choice: str, reason: str) -> None:
    """A disagreement as a job recorded it before the standing rules: it waits for a person."""
    (decision,) = [d for d in store.load(job).decisions if d.kind == kind]
    decision.step("claude", "disagreed", answer=claude_choice, why=reason)
    decision.to_person("disagreement", decision.disagreement_options,
                       f"Claude disagrees with {decision.actor}")
    decision.actor = decision.choice = None
    store.save_decision(job, decision)


def picture_record(store, job) -> dict:
    return next(r for r in records(store, job).values() if r["derivation"] == "transcribed")


def figure_of(store, job) -> dict:
    found = list_elements(store, job, "acme/doc/widget-design@v1.0")["elements"]
    (figure,) = [e for e in found if e["kind"] == "figure"]
    return figure


def test_a_transcription_that_jev_has_not_checked_is_in_no_record(store, root, fake, world):
    job, _ = transcribed(store, root, fake, world)
    assert records(store, job) == {}
    (picture,) = elements(store, job, kind="picture")
    assert (picture["state"], picture["record"]) == ("gap", None)
    assert picture["reason"].startswith("pending: Jev has not checked")
    figure = figure_of(store, job)
    assert figure["state"] == "gap" and figure["reason"] == picture["reason"]
    assert coverage(store, job)["diagrams"]["pictures"]["waiting"]["decide"] == 1


def test_a_transcription_whose_labels_are_in_the_picture_becomes_a_record(
        store, root, fake, world):
    job, _ = transcribed(store, root, fake, world)
    decide(store, job, says("holds"))
    record = picture_record(store, job)
    assert [n["label"] for n in record["nodes"]] == ["Order Planner", "Warehouse Broker"]
    assert [(e["derivation"], e["review"]["state"]) for e in record["edges"]] == [
        ("transcribed", "confirmed")]
    assert [n["review"]["actor"] for n in record["nodes"]] == ["jev", "jev"]
    assert record["checked"]["labels"] == [3, 3]
    assert queues.person_queue(store, job)["count"] == 0
    # The picture file went to OCR once, as a picture.
    assert [u["filename"] for u in fake.received].count("source.png") == 1
    figures = list_elements(store, job, "acme/doc/widget-design@v1.0")["elements"]
    (figure,) = [e for e in figures if e["kind"] == "figure"]
    assert figure["state"] == "recorded" and figure["diagram"] == record["cite"]
    version = store.directory / job / "documents" / "widget-design" / "v1.0"
    text = (version / "text.md").read_text(encoding="utf-8")
    assert record["cite"] in text
    body = text.split("\n---\n\n", 1)[1]
    header = yaml.safe_load((version / "record.yaml").read_text(encoding="utf-8"))
    assert header["text_bytes"] == len(body.encode("utf-8"))
    assert coverage(store, job)["documents"]["elements"]["gap"] == 0
    assert pending_pictures(store, job)["pictures"] == []


def claims(about_edge: str, about_nodes: str = "holds"):
    """A Jev that gives one answer about transcribed edges and another about node labels."""
    def reply(question, state):
        asked = question["instructions"]
        return (about_edge if "this edge" in asked else about_nodes), 0.97
    return b.BatchJev(reply)


@pytest.mark.parametrize(("answer", "expected"), [
    ("holds", ("confirmed", "jev")),
    ("silent", ("confirmed", "claude")),
])
def test_jev_checks_each_transcribed_edge(store, root, fake, world, answer, expected):
    job, _ = transcribed(store, root, fake, world)
    decide(store, job, claims(answer))
    (edge,) = picture_record(store, job)["edges"]
    assert (edge["review"]["state"], edge["review"].get("actor")) == expected
    assert queues.person_queue(store, job)["count"] == 0


def test_a_record_does_not_wait_when_jev_doubts_an_edge_that_claude_read(
        store, root, fake, world):
    job, _ = transcribed(store, root, fake, world)
    decide(store, job, claims("wrong"))
    assert queues.person_queue(store, job)["count"] == 0
    record = picture_record(store, job)
    (edge,) = record["edges"]
    assert (edge["review"]["state"], edge["review"]["actor"]) == ("confirmed", "code")
    assert edge["review"]["doubted_by_jev"] is True
    assert record["mermaid"].count("-->") == 1
    assert figure_of(store, job)["state"] == "recorded"


def test_a_node_label_that_jev_doubts_is_still_drawn_as_claude_read_it(
        store, root, fake, world):
    job, _ = transcribed(store, root, fake, world)
    decide(store, job, b.BatchJev(lambda q, state: (
        "wrong" if "node label from a picture: 'Order Planner'" in q["instructions"]
        else "holds", 0.97)))
    assert queues.person_queue(store, job)["count"] == 0
    record = picture_record(store, job)
    assert record["nodes"][0]["review"]["state"] == "confirmed"
    assert "Order Planner" in record["mermaid"]


@pytest.mark.parametrize(("given", "asked"), [
    ({"kind": "table", "reason": "a grid", "rows": [["Widget screen"], ["Save"]]},
     ["table row", "table row"]),
    ({"kind": "screenshot", "reason": "a dialog", "labels": ["Widget screen", "Save"]},
     ["label", "label"]),
])
def test_jev_checks_rows_and_labels_against_what_ocr_read(
        store, root, fake, world, given, asked):
    world.word(root / "Widget Design v1.0.docx", {"rId1": SCREEN})
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    transcribe_pictures(store, job, reader(fake), [{"id": the_picture(store, job), **given}])
    jev = b.BatchJev(lambda q, state: (
        "wrong" if "'Save'" in q["instructions"] else "holds", 0.97))
    decide(store, job, jev)
    ((state, questions),) = jev.asked
    # What OCR reads in the picture, and the text around it in the file, are the evidence.
    assert state["read_by_ocr"] == OCR[SCREEN] and CONTEXT in json.dumps(state)
    assert [q["instructions"].split(" from a picture")[0].removeprefix("Claude read this ")
            for q in questions.values()] == asked
    assert queues.person_queue(store, job)["count"] == 0
    assert len(records(store, job)) == 1


@pytest.mark.parametrize(("choice", "state"), [("accept", "recorded"), ("reject", "gap")])
def test_a_label_that_is_nowhere_in_the_file_goes_to_a_person(
        store, root, fake, world, choice, state):
    job, picture = transcribed(store, root, fake, world, nodes=[
        {"id": "a", "label": "Order Planner"}, {"id": "b", "label": "Billing Engine"}])
    assert queues.person_queue(store, job)["count"] == 0
    without_second_look(store, job)
    (item,) = queues.person_queue(store, job)["items"]
    assert item["kind"] == "failed-check" and "Billing Engine" in item["why"]
    assert "Order Planner" not in item["why"]
    assert records(store, job) == {}
    assert figure_of(store, job)["reason"].startswith("pending: a label check")
    # Nothing of it is judged before the labels are settled.
    decide(store, job, never_jev)
    settled = queues.settle(store, job, item["id"], choice, "looked at the picture")
    # An accepted transcription is no record before Jev has checked it, and the reply says so.
    assert settled.get("next") == ("decide" if choice == "accept" else None)
    assert records(store, job) == {}
    decide(store, job, says("holds"))
    assert figure_of(store, job)["state"] == state
    assert len(records(store, job)) == (choice == "accept")
    again = [i["id"] for i in pending_pictures(store, job)["pictures"]]
    assert again == ([picture] if choice == "reject" else [])


def test_a_picture_disagreement_of_an_earlier_run_waits_for_a_person_with_both_sides(
        store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    legacy_disagreement(store, job, "picture", "decoration", "a banner")
    (item,) = queues.person_queue(store, job)["items"]
    assert (item["kind"], item["options"]) == ("disagreement", ["decoration", "content"])
    card = Path(item["draft"]).read_text()
    # The card shows both sides, also when Jev had decided alone.
    assert "Jev: content" in card and "Claude: decoration" in card
    queues.settle(store, job, item["id"], "decoration", "a banner indeed")
    figures = list_elements(store, job, "acme/doc/widget-design@v1.0")["elements"]
    (figure,) = [e for e in figures if e["kind"] == "figure"]
    assert (figure["state"], figure["actor"]) == ("left out", "person")


def test_what_a_person_said_is_content_cannot_be_called_decoration_again(store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    given = {"id": the_picture(store, job), "kind": "decoration", "reason": "a banner"}
    legacy_disagreement(store, job, "picture", "decoration", "a banner")
    (item,) = queues.person_queue(store, job)["items"]
    queues.settle(store, job, item["id"], "content", "it is the flow")
    with pytest.raises(TranscriptionError, match="a person"):
        transcribe_pictures(store, job, reader(fake), [given])


@pytest.mark.parametrize(("given", "problem"), [
    ({"kind": "poem"}, "kind"),
    ({"reason": " "}, "reason"),
    ({"edges": [{"from": "a", "to": "z"}]}, "names no node"),
    ({"nodes": []}, "node"),
    ({"nodes": [{"id": "a", "label": "x"}, {"id": "a", "label": "y"}]}, "twice"),
    ({"kind": "table"}, "rows"),
    ({"id": "pic-000000000000"}, "no picture"),
])
def test_a_bad_transcription_applies_none_of_the_batch(store, root, fake, world, given, problem):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW, "rId2": SCREEN})
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    first, second = [i["id"] for i in pending_pictures(store, job)["pictures"]]
    good = {"id": first, "kind": "decoration", "reason": "ornament"}
    with pytest.raises(TranscriptionError, match=problem):
        transcribe_pictures(store, job, reader(fake),
                            [good, {**flow_transcription(second), **given}])
    assert len(pending_pictures(store, job)["pictures"]) == 2


def test_a_table_and_a_screenshot_keep_their_cells_and_labels(store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW, "rId2": SCREEN})
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    found = {i["id"]: Path(i["view"]).read_bytes() for i in pending_pictures(store, job)["pictures"]}
    flow = next(i for i, data in found.items() if data == FLOW)
    screen = next(i for i, data in found.items() if data == SCREEN)
    transcribe_pictures(store, job, reader(fake), [
        {"id": flow, "kind": "table", "reason": "a grid",
         "rows": [["Order Planner"], ["Warehouse Broker"]]},
        {"id": screen, "kind": "screenshot", "reason": "a dialog",
         "labels": ["Widget screen", "Save"]}])
    decide(store, job, says("holds"))
    made = {r["kind"]: r for r in records(store, job).values()}
    assert [r["cells"] for r in made["table"]["rows"]] == [["Order Planner"], ["Warehouse Broker"]]
    assert [x["text"] for x in made["screenshot"]["labels"]] == ["Widget screen", "Save"]
    assert queues.person_queue(store, job)["count"] == 0


def test_a_table_that_ocr_returns_as_cells_confirms_its_transcription(store, root, fake, world):
    grid = [["Gadget", "Colour of the gadget"], ["Sprocket", "Teal as shipped"]]
    ocr = Doc()
    # Docling returns the text of a picture of a table as the cells of a table, not as texts.
    ocr.table(grid)
    world.documents[SCREEN] = ocr.json()
    world.word(root / "Widget Design v1.0.docx", {"rId1": SCREEN})
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    transcribe_pictures(store, job, reader(fake), [
        {"id": the_picture(store, job), "kind": "table", "reason": "a grid", "rows": grid}])
    assert queues.person_queue(store, job)["count"] == 0
    decide(store, job, says("holds"))
    (record,) = records(store, job).values()
    assert record["checked"]["labels"] == [4, 4]


def test_a_later_job_gives_a_picture_the_decision_it_has(store, root, fake, world, tmp_path):
    job, _ = transcribed(store, root, fake, world)
    decide(store, job, says("holds"))
    other = tmp_path / "later"
    world.word(other / "Widget Design v2.0.docx", {"rId1": FLOW}, text="A newer text.")
    later, summary = run(store, other, fake)
    assert summary["pictures"]["outcomes"] == {"transcribed": 1}
    decide(store, later, never_jev)
    record = picture_record(store, later)
    assert record["reused_from"] == job
    assert [(e["review"]["state"], e["review"]["actor"]) for e in record["edges"]] == [
        ("confirmed", "jev")]


def test_another_namespace_decides_for_itself(store, root, fake, world, tmp_path):
    transcribed(store, root, fake, world)
    other = tmp_path / "other"
    world.word(other / "Widget Design v1.0.docx", {"rId1": FLOW})
    job = scan_folder(other, store)["job"]
    extract_documents(store, job, reader(fake), namespace="globex")
    summary = extract_diagrams(store, job)
    assert summary["pictures"]["outcomes"] == {"waiting for decide": 1}


def test_a_document_without_a_record_is_listed_as_waiting(store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    job = scan_folder(root, store)["job"]
    summary = extract_diagrams(store, job, namespace="acme")
    assert summary["documents_waiting"]["count"] == 1
    extract_documents(store, job, reader(fake))
    assert extract_diagrams(store, job)["pictures"]["unique"] == 1


def test_a_vml_picture_the_reader_missed_is_detected_and_read(store, root, fake, world):
    body = w.p("Landscape", style="Heading1") + w.p(CONTEXT) + (
        f"<w:tbl><w:tr>{w.tc(w.p('<w:r><w:pict><v:imagedata r:id=\"rId1\"/></w:pict></w:r>'))}"
        "</w:tr></w:tbl>")
    data = w.docx(root / "Widget Design v1.0.docx", body, media={"rId1": FLOW}).read_bytes()
    doc = Doc()
    doc.heading("Landscape")
    doc.text(CONTEXT)
    doc.table([[""]])
    world.documents[data] = doc.json()
    job, summary = run(store, root, fake)
    assert summary["pictures"]["unique"] == 1
    decide(store, job, judge("content"))
    (item,) = pending_pictures(store, job)["pictures"]
    assert Path(item["view"]).read_bytes() == FLOW


def test_renderings_of_untold_metafiles_reach_no_judge_and_no_transcription(
        store, root, fake, world):
    names = ("Order Planner", "Warehouse Broker", "Billing Engine")
    media = {f"rId{n}": m.emf(m.text(100, 50, name)) for n, name in enumerate(names, 1)}
    body = w.p("Landscape", style="Heading1") + "".join(w.p(w.blip(rid)) for rid in media)
    data = w.docx(root / "Widget Design v1.0.docx", body, media=media).read_bytes()
    doc = Doc()
    doc.heading("Landscape")
    doc.picture(FLOW, (600, 300))
    doc.picture(SCREEN, (640, 400))
    world.documents[data] = doc.json()
    job = scan_folder(root, store)["job"]
    summary = extract_documents(store, job, reader(fake), namespace="acme")
    assert summary["unsure_drawing_places"] == {"renderings_left_out": 2, "mixed": 0}
    assert extract_diagrams(store, job)["pictures"]["unique"] == 3
    decide(store, job, never_jev)
    assert pending_pictures(store, job)["pictures"] == []
    read = [label["text"] for record in records(store, job).values() for label in record["labels"]]
    assert sorted(read) == sorted(names)


def test_a_metafile_that_code_cannot_read_keeps_the_renderings_as_its_view(
        store, root, fake, world):
    glyphs = m.emf(m.text(100, 50, "ab", options=0x10))
    cut_off = m.emf()[:60]
    media = {"rId1": m.emf(m.text(100, 50, "Billing Engine")), "rId2": glyphs, "rId3": cut_off}
    body = w.p("Landscape", style="Heading1") + w.p(CONTEXT) + "".join(
        w.p(w.blip(rid)) for rid in media)
    data = w.docx(root / "Widget Design v1.0.docx", body, media=media).read_bytes()
    doc = Doc()
    doc.heading("Landscape")
    doc.text(CONTEXT)
    doc.picture(FLOW, (600, 300))
    doc.picture(SCREEN, (640, 400))
    world.documents[data] = doc.json()
    job = scan_folder(root, store)["job"]
    summary = extract_documents(store, job, reader(fake), namespace="acme")
    assert summary["unsure_drawing_places"] == {"renderings_left_out": 0, "mixed": 1}
    diagrams = extract_diagrams(store, job)
    assert list(diagrams)[:3] == ["job", "left_out", "gaps"]
    assert diagrams["failed"]["count"] == 0
    decide(store, job, judge("content"))
    views = {Path(item["view"]).read_bytes() for item in pending_pictures(store, job)["pictures"]}
    assert views == {FLOW, SCREEN}
    assert [label["text"] for record in records(store, job).values()
            for label in record["labels"]] == ["Billing Engine"]


@pytest.mark.parametrize("outline", [True, False])
def test_a_rendering_on_a_transparent_background_shows_its_metafile_only_if_drawn_on(
        store, root, fake, world, outline):
    rendering = p.transparent(outline)
    media = {"rId1": m.emf(m.text(100, 50, "ab", options=0x10))}
    body = w.p("Landscape", style="Heading1") + w.p(CONTEXT) + w.p(w.blip("rId1"))
    data = w.docx(root / "Widget Design v1.0.docx", body, media=media).read_bytes()
    doc = Doc()
    doc.heading("Landscape")
    doc.text(CONTEXT)
    doc.picture(rendering, (600, 300))
    world.documents[data] = doc.json()
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    views = [Path(item["view"]).read_bytes() for item in pending_pictures(store, job)["pictures"]]
    assert views == ([rendering] if outline else [])


_KINDS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
# An embedded object of a Word file, as a run of its content.
_HELD = ('<w:r><w:object><o:OLEObject xmlns:o="urn:schemas-microsoft-com:office:office" '
         'r:id="ole1"/></w:object></w:r>')


def related(**targets: tuple[str, str]) -> bytes:
    """A relationships part: {id: (kind, target)}."""
    listed = "".join(f'<Relationship Id="{rid}" Type="{_KINDS}/{kind}" Target="{target}"/>'
                     for rid, (kind, target) in targets.items())
    return ('<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f"{listed}</Relationships>").encode()


def test_a_visio_drawing_inside_a_document_is_read_exactly(store, root, fake, world, tmp_path):
    drawing = v.vsdx(tmp_path / "inner.vsdx", [v.page(
        v.shape(1, v.at(1, 5), "Receive widget") + v.shape(2, v.at(4, 5), "Check widget")
        + v.shape(3, v.line((1.5, 5), (3.5, 5))),
        v.glue(3, "Begin", 1) + v.glue(3, "End", 2))]).read_bytes()
    part = "embeddings/Microsoft_Visio_Drawing.vsdx"
    path = w.docx(root / "Widget Design v1.0.docx", w.p("Flow below.", _HELD),
                  extra={f"word/{part}": drawing,
                         "word/_rels/document.xml.rels": related(ole1=("package", part))})
    doc = Doc()
    doc.text("Flow below.")
    world.documents[path.read_bytes()] = doc.json()
    job, _ = run(store, root, fake)
    (record,) = records(store, job).values()
    assert record["id"] == "acme/diagram/widget-design.microsoft-visio-drawing"
    assert [e["derivation"] for e in record["edges"]] == ["exact"]


_BY_REMOVED = "only content that a tracked change removed refers to it"
_BY_NONE = "no content of the document refers to it"


@pytest.mark.parametrize(("holder", "reason"), [
    ("deletion", _BY_REMOVED), ("note of a deletion", _BY_REMOVED),
    ("nothing", _BY_NONE), ("note that nothing refers to", _BY_NONE)])
def test_a_visio_drawing_that_no_content_that_stays_holds_is_left_out(
        store, root, fake, tmp_path, holder, reason):
    drawing = v.vsdx(tmp_path / "inner.vsdx", [v.page(
        v.shape(1, v.at(1, 5), "Withdrawn step"))]).read_bytes()
    held = related(ole1=("package", "embeddings/old.vsdx"))
    body, footnotes, relations = w.p("Flow below."), "", "word/_rels/document.xml.rels"
    if holder == "deletion":
        body = w.p("Flow below.", w.change("del", 1, _HELD))
    elif holder != "nothing":
        footnotes = f'<w:footnote w:id="2"><w:p>{_HELD}</w:p></w:footnote>'
        relations = "word/_rels/footnotes.xml.rels"
        if holder == "note of a deletion":
            body = w.p("Flow below.", w.change("del", 1, w.ref("footnote", 2)))
    w.docx(root / "Widget Design v1.0.docx", body, footnotes=footnotes,
           extra={"word/embeddings/old.vsdx": drawing, relations: held})
    doc = Doc()
    doc.text("Flow below.")
    # The reader is sent a copy of the file with its changes marked, so its bytes are not known.
    fake.document = doc.json()
    job, _ = run(store, root, fake)
    assert records(store, job) == {}
    listed = {e["id"].partition("#")[2]: (e["kind"], e["actor"], e["reason"])
              for e in elements(store, job, state="left out")}
    assert listed["word/embeddings/old.vsdx"] == ("drawing", "code", reason)


def test_the_preview_of_a_visio_drawing_in_a_footnote_points_to_its_record(
        store, root, fake, tmp_path):
    drawing = v.vsdx(tmp_path / "inner.vsdx", [v.page(
        v.shape(1, v.at(1, 5), "Receive widget"))]).read_bytes()
    shown_as = _HELD.replace("<w:object>",
                             '<w:object><v:shape><v:imagedata r:id="prev"/></v:shape>')
    w.docx(root / "Widget Design v1.0.docx", w.p("Flow below.", w.ref("footnote", 2)),
           footnotes=f'<w:footnote w:id="2"><w:p>{shown_as}</w:p></w:footnote>',
           extra={"word/embeddings/inner.vsdx": drawing, "word/media/prev.png": FLOW,
                  "word/_rels/footnotes.xml.rels": related(
                      ole1=("package", "embeddings/inner.vsdx"),
                      prev=("image", "media/prev.png"))})
    doc = Doc()
    doc.text("Flow below.")
    fake.document = doc.json()
    job, summary = run(store, root, fake)
    assert summary["pictures"]["outcomes"] == {"read from its drawing": 1}
    (inner,) = records(store, job)
    (picture,) = elements(store, job, kind="picture")
    assert picture["record"] == inner


@pytest.mark.parametrize("with_record", [False, True])
def test_the_preview_of_a_visio_drawing_on_a_slide_points_to_its_record(
        store, root, fake, tmp_path, with_record):
    drawing = v.vsdx(tmp_path / "inner.vsdx", [v.page(
        v.shape(1, v.at(1, 5), "Receive widget") + v.shape(2, v.at(4, 5), "Check widget")
        + v.shape(3, v.line((1.5, 5), (3.5, 5))),
        v.glue(3, "Begin", 1) + v.glue(3, "End", 2))]).read_bytes()
    sl.deck(root / "Widget Flow v1.0.pptx", [sl.ole(2, "ole1", "prev")], media={"prev": FLOW},
            embedded={"ole1": drawing})
    job = scan_folder(root, store)["job"]
    if with_record:
        extract_documents(store, job, reader(fake), namespace="acme")
    summary = extract_diagrams(store, job, namespace="acme")
    assert summary["pictures"]["outcomes"] == {"read from its drawing": 1}
    (inner,) = [key for key in records(store, job) if "ole1" in key]
    (picture,) = elements(store, job, kind="picture")
    assert picture["record"] == inner
    if with_record:
        figures = list_elements(store, job, "acme/doc/widget-flow@v1.0")["elements"]
        assert [e["diagram"] for e in figures if e["kind"] == "figure"] == [inner]


def test_what_only_a_slide_that_is_not_shown_refers_to_is_listed_as_left_out(
        store, root, fake, tmp_path):
    drawing = v.vsdx(tmp_path / "inner.vsdx", [v.page(v.shape(1, v.at(1, 5), "Receive widget"))
                                               ]).read_bytes()
    path = sl.deck(root / "Widget Flow v1.0.pptx", [sl.ole(2, "ole1", "prev")],
                   media={"prev": FLOW}, embedded={"ole1": drawing})
    namespaces = ('xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                  'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
                  'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"')
    kinds = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    targets = {"back": ("image", "../media/back.png"), "old": ("image", "../media/old.png"),
               "prev": ("image", "../media/prev.png"),
               "ole2": ("package", "../embeddings/ole2.vsdx")}
    with zipfile.ZipFile(path, "a") as deck:
        deck.writestr("ppt/slides/slide2.xml", (
            f'<p:sld {namespaces}><p:cSld><p:bg><p:bgPr><a:blipFill><a:blip r:embed="back"/>'
            f"</a:blipFill></p:bgPr></p:bg><p:spTree>{sl.ole(2, 'ole2', 'old')}"
            f"{sl.pic(5, (60, 10, 20, 10), 'prev')}</p:spTree></p:cSld></p:sld>"))
        deck.writestr("ppt/slides/_rels/slide2.xml.rels", (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(f'<Relationship Id="{rid}" Type="{kinds}/{kind}" Target="{target}"/>'
                      for rid, (kind, target) in targets.items()) + "</Relationships>"))
        deck.writestr("ppt/media/back.png", SCREEN)
        deck.writestr("ppt/media/old.png", LOGO)
        deck.writestr("ppt/embeddings/ole2.vsdx", drawing)
        deck.writestr("ppt/embeddings/loose.vsdx", drawing)
    job = scan_folder(root, store)["job"]
    summary = extract_diagrams(store, job, namespace="acme")
    assert summary["pictures"]["outcomes"] == {"read from its drawing": 1}
    (read,) = records(store, job)
    assert "ole1" in read
    listed = {e["id"].partition("#")[2]: (e["kind"], e["actor"], e["reason"])
              for e in elements(store, job, state="left out") if "#ppt/" in e["id"]}
    unshown = "only a slide that the presentation does not show refers to it"
    assert listed == {
        "ppt/media/back.png": ("picture", "code", unshown),
        "ppt/media/old.png": ("picture", "code", unshown),
        "ppt/embeddings/ole2.vsdx": ("drawing", "code", unshown),
        "ppt/embeddings/loose.vsdx": ("drawing", "code", "no slide refers to it")}


@pytest.mark.parametrize("where", ["transcription", "ocr"])
def test_a_transcribed_edge_that_reads_like_credentials_never_reaches_jev(
        store, root, fake, world, where):
    secret = "Password=Zx81hunter22"
    if where == "ocr":
        seen = Doc()
        for text in (*OCR[FLOW], secret):
            seen.text(text)
        world.documents[FLOW] = seen.json()
        job, _ = transcribed(store, root, fake, world)
    else:
        job, _ = transcribed(store, root, fake, world,
                             edges=[{"from": "a", "to": "b", "label": secret}])
        (item,) = queues.person_queue(store, job)["items"]
        assert "hunter22" not in item["why"] and "withheld" in item["why"]
        queues.settle(store, job, item["id"], "accept", "it is on the picture")
    decide(store, job, never_jev)
    (edge,) = picture_record(store, job)["edges"]
    assert (edge["review"]["state"], edge["review"]["actor"]) == ("confirmed", "claude")


def test_a_reused_transcription_keeps_who_accepted_its_labels(
        store, root, fake, world, tmp_path):
    job, _ = transcribed(store, root, fake, world, nodes=[
        {"id": "a", "label": "Order Planner"}, {"id": "b", "label": "Billing Engine"}])
    without_second_look(store, job)
    (item,) = queues.person_queue(store, job)["items"]
    queues.settle(store, job, item["id"], "accept", "the picture shows it")
    decide(store, job, says("holds"))
    accepted = picture_record(store, job)["review"]
    other = tmp_path / "later"
    world.word(other / "Widget Design v2.0.docx", {"rId1": FLOW}, text="A newer text.")
    later, _ = run(store, other, fake)
    assert accepted["actor"] == "person"
    assert picture_record(store, later)["review"] == accepted


def before_masking(transcription: dict, secret: str) -> dict:
    """A transcription as a job kept it before masking: no list of masks, and a secret in it."""
    del transcription["masked"]
    transcription["reason"] = f"it shows {secret}"
    transcription["nodes"][0]["label"] = f"Admin password: {secret}"
    return transcription


@pytest.mark.parametrize("copied", [False, True], ids=["register", "copied into a later job"])
def test_a_transcription_registered_before_masking_is_judged_again(
        store, root, fake, world, tmp_path, copied):
    job, _ = transcribed(store, root, fake, world)
    decide(store, job, says("holds"))
    (kept,) = (store.directory / "pictures").rglob("*.json")
    other = tmp_path / "later"
    world.word(other / "Widget Design v2.0.docx", {"rId1": FLOW}, text="A newer text.")
    later = None
    if copied:
        later, _ = run(store, other, fake)
        assert records(store, later)
    entry = json.loads(kept.read_text())
    before_masking(entry["transcription"], LOGIN)
    kept.write_text(json.dumps(entry))
    if later:
        copy = store.directory / later / "diagrams" / "reused.jsonl"
        copy.write_text(json.dumps(entry) + "\n")
        summary = extract_diagrams(store, later)
    else:
        later, summary = run(store, other, fake)
    assert summary["pictures"]["outcomes"] == {"waiting for decide": 1}
    assert records(store, later) == {}
    jev = judge("content", "holds")
    decided = decide(store, later, jev)
    picture = the_picture(store, later)
    transcribe_pictures(store, later, reader(fake), [flow_transcription(picture)])
    checked = decide(store, later, jev)
    assert [n["label"] for n in picture_record(store, later)["nodes"]] == [
        "Order Planner", "Warehouse Broker"]
    replies = [summary, decided, checked, coverage(store, later), elements(store, later),
               [state for state, _ in jev.asked], [asked for _, asked in jev.asked],
               {k: r for k, r in records(store, later).items()}]
    assert LOGIN not in json.dumps(replies)
    assert LOGIN not in json.dumps(json.loads(kept.read_text()))


@pytest.mark.parametrize("waits_for", ["person", "claude"])
def test_a_transcription_of_a_job_kept_before_masking_is_not_read(
        store, root, fake, world, waits_for):
    changes = ({"nodes": [{"id": "a", "label": "Order Planner"},
                          {"id": "b", "label": "Ledger Vault"}]} if waits_for == "person" else {})
    job, picture = transcribed(store, root, fake, world, **changes)
    if waits_for == "claude":
        decide(store, job, says("silent"))
    state = store.directory / job / "diagrams"
    (line,) = (state / "transcriptions.jsonl").read_text().splitlines()
    (state / "transcriptions.jsonl").write_text(
        json.dumps(before_masking(json.loads(line), LOGIN)) + "\n")
    (ocr,) = (state / "ocr").glob("*.json")
    ocr.write_text(json.dumps([*OCR[FLOW], f"Admin password: {TYPED}"]))
    asked = [d for d in store.load(job).decisions if d.ref.count(":")]
    assert asked
    for decision in asked:
        decision.about = decision.escalation = f"Admin password: {LOGIN}"
        store.save_decision(job, decision)

    # Before anything writes the job again, and after.
    replies = [queues.pending(store, job, 20), queues.person_queue(store, job),
               pending_pictures(store, job), coverage(store, job), elements(store, job)]
    assert (replies[0]["count"], replies[1]["count"]) == (0, 0)
    assert replies[2]["count"] == 1
    replies.append(extract_diagrams(store, job))
    replies.append(decide(store, job, never_jev))
    counts = coverage(store, job)["ladder"]
    assert (counts["waiting_for_claude"], counts["person_queue"]["count"]) == (0, 0)
    assert records(store, job) == {}
    assert not list((store.directory / job / "queue").glob("*.md"))

    replies.append(transcribe_pictures(store, job, reader(fake), [flow_transcription(picture)]))
    jev = says("holds")
    replies.append(decide(store, job, jev))
    assert [n["label"] for n in picture_record(store, job)["nodes"]] == [
        "Order Planner", "Warehouse Broker"]
    replies += [queues.pending(store, job, 20), queues.person_queue(store, job), coverage(
        store, job), elements(store, job), records(store, job), jev.asked]
    ledger = (state / "ledger.jsonl").read_text()
    held = json.dumps(replies) + ledger + "".join(f.read_text() for f in ocr.parent.glob("*"))
    assert LOGIN not in held and TYPED not in held


def test_a_run_that_changes_nothing_writes_no_document_record(store, root, fake, world):
    job, _ = transcribed(store, root, fake, world)
    decide(store, job, says("holds"))
    version = store.directory / job / "documents" / "widget-design" / "v1.0"
    kept = list((store.directory / "pictures").rglob("*.json"))
    files = [version / "record.yaml", version / "ledger.jsonl", version / "text.md", *kept]
    before = [f.stat().st_ino for f in files]
    decide(store, job, never_jev)
    assert kept and [f.stat().st_ino for f in files] == before


def test_without_a_converter_a_picture_file_is_still_detected(store, root):
    b.write(root / "flow.png", FLOW)
    job = scan_folder(root, store)["job"]
    summary = extract_diagrams(store, job)
    assert summary["pictures"]["unique"] == 1
    jev = judge("content")
    decide(store, job, jev)
    picture = the_picture(store, job)
    with pytest.raises(ConverterUnavailable):
        transcribe_pictures(store, job, DoclingReader(None, LocalDocling(version=lambda: None)),
                            [flow_transcription(picture)])


def test_a_slide_text_that_the_reading_loses_fails_the_content_check(store, root, fake):
    # A shape with no id of its own, which the reader cannot place.
    unnamed = ("<p:sp><p:nvSpPr><p:cNvSpPr/><p:nvPr/></p:nvSpPr><p:spPr/><p:txBody><a:p><a:r>"
               "<a:t>Returns desk</a:t></a:r></a:p></p:txBody></p:sp>")
    sl.deck(root / "Widget Interfaces v1.0.pptx", [sl.interfaces() + unnamed])
    job, _ = run(store, root, fake)
    (gap,) = elements(store, job, state="gap")
    assert (gap["role"], gap["text"]) == ("content check", "Returns desk")
    assert "the record does not" in gap["reason"]


def test_a_reading_that_holds_every_source_text_passes_the_content_check(
        store, root, fake):
    table = ('<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="30" name="t"/><p:cNvGraphicFramePr/>'
             "<p:nvPr/></p:nvGraphicFramePr><a:graphic><a:graphicData "
             'uri="http://schemas.openxmlformats.org/drawingml/2006/table"><a:tbl><a:tr><a:tc>'
             "<a:txBody><a:p><a:r><a:t>Queue name</a:t></a:r></a:p></a:txBody></a:tc></a:tr>"
             "</a:tbl></a:graphicData></a:graphic></p:graphicFrame>")
    sl.deck(root / "Widget Interfaces v1.0.pptx", [
        sl.interfaces() + table + sl.pic(31, (110, 2, 10, 8), "img", "Company mark")],
        media={"img": ICON})
    v.vsdx(root / "Layout.vsdx", [v.page(
        v.shape(1, v.at(1, 5), "Dock", kind="Group", children=v.shape(6, v.at(0.1, 0.1), "Dock")
                + v.shape(7, v.at(0.2, 0.2), "Bay 4"))
        + v.foreign(9, "img1"))], media={"img1": SCREEN})
    drawings(root / "more")
    job, _ = run(store, root, fake)
    assert elements(store, job, role="content check") == []
    (left,) = elements(store, job, role="table")
    assert left["text"] == "Queue name"


def test_the_ledger_of_diagrams_pages_and_filters(store, root, fake):
    drawings(root)
    job, _ = run(store, root, fake)
    page = list_diagram_elements(store, job, state="recorded", offset=2, limit=3)
    assert len(page["elements"]) == 3 and page["not_listed"] == page["count"] - 5
    with pytest.raises(ValueError, match="state"):
        list_diagram_elements(store, job, state="lost")


def test_the_picture_behind_a_slide_is_detected_as_decoration(store, root, fake):
    sl.deck(root / "Widgets.pptx", [sl.interfaces()], media={"bg": SCREEN}, background="bg")
    job = scan_folder(root, store)["job"]
    summary = extract_diagrams(store, job)
    assert summary["pictures"]["outcomes"] == {"decoration": 1}
    (picture,) = elements(store, job, kind="picture")
    assert "background" in picture["reason"]


def test_pictures_of_a_visio_page_are_detected(store, root, fake):
    v.vsdx(root / "Layout.vsdx", [v.page(v.shape(1, v.at(1, 5), "Dock") + v.foreign(9, "img1"))],
           media={"img1": SCREEN})
    job, summary = run(store, root, fake)
    assert summary["pictures"]["unique"] == 1
    (picture,) = elements(store, job, kind="picture")
    assert picture["sha256"] == hashlib.sha256(SCREEN).hexdigest() and picture["state"] == "gap"


# -- beside the bloat pass ----------------------------------------------------------------------

def figures_of(store, job) -> list[dict]:
    found = list_elements(store, job, "acme/doc/widget-design@v1.0")["elements"]
    return [e for e in found if e["kind"] == "figure"]


def record_text(store, job) -> str:
    return (store.directory / job / "documents" / "widget-design" / "v1.0" / "text.md").read_text()


def test_a_figure_that_a_person_restores_is_not_left_out_as_decoration_again(
        store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": ICON})
    job, _ = run(store, root, fake)
    (figure,) = figures_of(store, job)
    assert figure["state"] == "left out"
    restore(store, job, figure["id"], "the reader needs the icon")
    decide(store, job, never_jev)
    extract_diagrams(store, job)
    (figure,) = figures_of(store, job)
    assert (figure["state"], figure["actor"]) == ("gap", "person")
    header = yaml.safe_load((store.directory / job / "documents" / "widget-design" / "v1.0"
                             / "record.yaml").read_text())
    assert [(f["state"], f["actor"]) for f in header["figures"]] == [("gap", "person")]
    assert record_text(store, job).count("[[figure fig01]]") == 1


def test_a_copy_of_a_decoration_picture_stays_left_out_as_a_repeat(store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": ICON, "rId2": ICON})
    job, _ = run(store, root, fake)
    decide(store, job, never_jev)
    first, copy = figures_of(store, job)
    assert (first["state"], first["actor"]) == ("left out", "code")
    assert (copy["state"], copy["rule"], copy["same_as"]) == (
        "left out", "repeated-picture", first["id"])


def test_a_section_with_a_decoration_picture_is_not_asked_as_empty(store, root, fake, world):
    body = (w.p("Landscape", style="Heading1") + w.p(CONTEXT)
            + w.p("Badge", style="Heading1") + w.p("N/A") + w.p(w.blip("rId1")))
    data = w.docx(root / "Widget Design v1.0.docx", body, media={"rId1": ICON}).read_bytes()
    doc = Doc()
    doc.heading("Landscape")
    doc.text(CONTEXT)
    doc.heading("Badge")
    doc.text("N/A")
    doc.picture(ICON, (600, 300))
    world.documents[data] = doc.json()
    job, _ = run(store, root, fake)
    jev = Nouls()
    decide(store, job, jev)
    assert jev.requests == []
    assert "Badge" in record_text(store, job) and "[[figure fig01]]" in record_text(store, job)


def test_a_diagram_question_never_replaces_a_decision_of_a_stopped_run(
        store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": FLOW})
    credential = "Confidential: the token is -----BEGIN PRIVATE KEY----- here"
    doc = Doc()
    doc.text(SIGN_OFF)
    doc.text(credential)
    notes = b.titled_pdf(root / "Broker Notes v1.0.pdf", "Broker Notes").read_bytes()
    world.documents[notes] = doc.json()
    job = scan_folder(root, store)["job"]
    extract_documents(store, job, reader(fake), namespace="acme")
    with pytest.raises(LadderStopped):
        decide(store, job, Nouls(lambda _: SystemOnePermanent("401")))
    (kept,) = store.load(job).decisions
    extract_diagrams(store, job)
    decide(store, job, judge("content"))
    decisions = store.load(job).decisions
    assert any(d.kind == "picture" for d in decisions)
    assert next(d for d in decisions if d.id == kept.id).record() == kept.record()


def test_ocr_keeps_table_grid_with_positions_spans_and_headers(store, root, fake, world):
    ocr = Doc()
    ocr.text("Part Matrix")
    # Docling frequently emits table_cells out of (row, col) order; the saved grid and texts
    # must come out in reading order with default-valued cell keys omitted.
    full_cells = [
        {"start_row_offset_idx": 2, "start_col_offset_idx": 2, "row_span": 1, "col_span": 1,
         "column_header": False, "row_header": False, "row_section": False, "text": "Brass"},
        {"start_row_offset_idx": 0, "start_col_offset_idx": 2, "row_span": 1, "col_span": 1,
         "column_header": True, "row_header": False, "row_section": False, "text": "Finish"},
        {"start_row_offset_idx": 1, "start_col_offset_idx": 2, "row_span": 1, "col_span": 1,
         "column_header": False, "row_header": False, "row_section": False, "text": "Teal"},
        {"start_row_offset_idx": 0, "start_col_offset_idx": 0, "row_span": 1, "col_span": 2,
         "column_header": True, "row_header": False, "row_section": False, "text": "Part"},
        {"start_row_offset_idx": 2, "start_col_offset_idx": 1, "row_span": 1, "col_span": 1,
         "column_header": False, "row_header": False, "row_section": True, "text": "Gear"},
        {"start_row_offset_idx": 1, "start_col_offset_idx": 0, "row_span": 2, "col_span": 1,
         "column_header": False, "row_header": True, "row_section": False, "text": "Drive"},
        {"start_row_offset_idx": 1, "start_col_offset_idx": 1, "row_span": 1, "col_span": 1,
         "column_header": False, "row_header": False, "row_section": False, "text": "Sprocket"},
    ]
    minimal_cells = [
        {"start_row_offset_idx": 0, "start_col_offset_idx": 1, "text": "W-12"},
        {"start_row_offset_idx": 0, "start_col_offset_idx": 0, "text": "Code"},
    ]
    document = ocr.json()
    document["tables"] = [
        {"label": "table", "data": {"num_rows": 3, "num_cols": 3, "table_cells": full_cells}},
        {"label": "table", "data": {"table_cells": minimal_cells}},
    ]
    world.documents[SCREEN] = document
    world.word(root / "Widget Design v1.0.docx", {"rId1": SCREEN})
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    # The label check stays order-insensitive even when rows appear in another order.
    transcribe_pictures(store, job, reader(fake), [{
        "id": the_picture(store, job), "kind": "table", "reason": "a parts matrix",
        "rows": [["Gear", "Brass"], ["Part", "Finish"], ["Sprocket", "Teal"]],
    }])
    assert queues.person_queue(store, job)["count"] == 0

    sha = hashlib.sha256(SCREEN).hexdigest()
    state = DiagramState(store.directory / job)
    saved = json.loads((state.directory / "ocr" / f"{sha}.json").read_text(encoding="utf-8"))
    expected_texts = ["Part Matrix", "Part", "Finish", "Drive", "Sprocket", "Teal", "Gear",
                      "Brass", "Code", "W-12"]
    assert saved["texts"] == expected_texts
    assert saved["tables"] == [
        {
            "num_rows": 3,
            "num_cols": 3,
            "cells": [
                {"row": 0, "col": 0, "col_span": 2, "column_header": True, "text": "Part"},
                {"row": 0, "col": 2, "column_header": True, "text": "Finish"},
                {"row": 1, "col": 0, "row_span": 2, "row_header": True, "text": "Drive"},
                {"row": 1, "col": 1, "text": "Sprocket"},
                {"row": 1, "col": 2, "text": "Teal"},
                {"row": 2, "col": 1, "row_section": True, "text": "Gear"},
                {"row": 2, "col": 2, "text": "Brass"},
            ],
        },
        {
            # No invented num_rows, num_cols, spans or header flags.
            "cells": [
                {"row": 0, "col": 0, "text": "Code"},
                {"row": 0, "col": 1, "text": "W-12"},
            ],
        },
    ]
    # Readers treat missing spans as 1 and missing header flags as False.
    reconstructed = [
        (c["row"], c["col"], c.get("row_span", 1), c.get("col_span", 1),
         c.get("column_header", False), c.get("row_header", False),
         c.get("row_section", False), c["text"])
        for c in saved["tables"][0]["cells"]
    ]
    expected_from_docling = sorted(
        (c["start_row_offset_idx"], c["start_col_offset_idx"], c["row_span"], c["col_span"],
         c["column_header"], c["row_header"], c["row_section"], c["text"])
        for c in full_cells
    )
    assert reconstructed == expected_from_docling
    assert state.ocr(sha) == expected_texts

    jev = says("holds")
    decide(store, job, jev)
    ((jev_state, _),) = jev.asked
    assert jev_state["read_by_ocr"] == expected_texts


def test_ocr_compact_large_table_stays_under_state_bytes(store, root, fake, world):
    headers = ["Item", "Region", "Queue", "Batch", "Status", "Notes"]
    rows = [headers] + [
        [f"W-{r:03d}", f"Zone-{r % 4}", f"Q_{r:02d}", f"B{r:02d}", "Active", f"Note {r}"]
        for r in range(1, 20)
    ]
    ocr = Doc()
    ocr.table(rows)
    # Match real Docling output, which writes row_section=False on every cell as well.
    for cell in ocr.d["tables"][0]["data"]["table_cells"]:
        cell["row_section"] = False
    world.documents[SCREEN] = ocr.json()
    world.word(root / "Widget Design v1.0.docx", {"rId1": SCREEN})
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    transcribe_pictures(store, job, reader(fake), [
        {"id": the_picture(store, job), "kind": "table", "reason": "a large matrix",
         "rows": rows[:3]}])
    assert queues.person_queue(store, job)["count"] == 0

    sha = hashlib.sha256(SCREEN).hexdigest()
    state = DiagramState(store.directory / job)
    saved = json.loads((state.directory / "ocr" / f"{sha}.json").read_text(encoding="utf-8"))
    assert saved["texts"] == [cell for row in rows for cell in row]
    (table,) = saved["tables"]
    assert (table["num_rows"], table["num_cols"]) == (20, 6)
    assert len(table["cells"]) == 120
    for cell in table["cells"]:
        assert cell.get("row_span") != 1 and cell.get("col_span") != 1
        assert cell.get("column_header") is not False
        assert cell.get("row_header") is not False
        assert cell.get("row_section") is not False
    # Compact tables (and the full reading including texts) stay well under STATE_BYTES.
    assert json_bytes(saved["tables"]) < STATE_BYTES
    assert json_bytes(saved) < STATE_BYTES
    # Verbose cells carrying all defaults on this same table would have exceeded STATE_BYTES.
    verbose = [{
        "num_rows": 20, "num_cols": 6,
        "cells": [
            {"row": c["row"], "col": c["col"], "row_span": 1, "col_span": 1,
             "column_header": c.get("column_header", False), "row_header": False,
             "row_section": False, "text": c["text"]}
            for c in table["cells"]
        ],
    }]
    assert json_bytes(verbose) > STATE_BYTES


def test_ocr_without_tables_saves_empty_tables_and_old_flat_readings_still_load(
        store, root, fake, world):
    world.word(root / "Widget Design v1.0.docx", {"rId1": SCREEN})
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    transcribe_pictures(store, job, reader(fake), [
        {"id": the_picture(store, job), "kind": "screenshot", "reason": "a dialog",
         "labels": ["Widget screen", "Save"]}])
    sha = hashlib.sha256(SCREEN).hexdigest()
    state = DiagramState(store.directory / job)
    ocr_file = state.directory / "ocr" / f"{sha}.json"
    assert json.loads(ocr_file.read_text(encoding="utf-8")) == {"texts": OCR[SCREEN], "tables": []}
    assert state.ocr(sha) == OCR[SCREEN]

    # A reading saved before this change (a plain JSON list) still loads everywhere.
    legacy = ["Widget screen", "Save", "Legacy line"]
    ocr_file.write_text(json.dumps(legacy), encoding="utf-8")
    assert state.ocr(sha) == legacy
    jev = says("holds")
    decide(store, job, jev)
    ((jev_state, _),) = jev.asked
    assert jev_state["read_by_ocr"] == legacy


def test_secrets_in_ocr_table_cells_are_masked_in_saved_grid(store, root, fake, world):
    token = "ghp_" + "a1B2c3D4" * 5
    ocr = Doc()
    ocr.table([
        ["Service", "Login", "Key"],
        ["Planner", f"Admin password: {LOGIN}", token],
        # A label still marks the next text of OCR when an empty cell stands between them.
        ["Admin password:", "", TYPED],
    ])
    world.documents[SCREEN] = ocr.json()
    world.word(root / "Widget Design v1.0.docx", {"rId1": SCREEN})
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    transcribe_pictures(store, job, reader(fake), [
        {"id": the_picture(store, job), "kind": "screenshot", "reason": "a credentials screen",
         "labels": ["Service", "Planner"]}])
    assert queues.person_queue(store, job)["count"] == 0

    sha = hashlib.sha256(SCREEN).hexdigest()
    state = DiagramState(store.directory / job)
    saved = json.loads((state.directory / "ocr" / f"{sha}.json").read_text(encoding="utf-8"))
    assert state.ocr(sha) == saved["texts"] == [
        "Service", "Login", "Key", "Planner", "Admin password: [masked]", "[masked]",
        "Admin password:", "[masked]"]
    (table,) = saved["tables"]
    assert {(c["row"], c["col"]): c["text"] for c in table["cells"]} == {
        (0, 0): "Service", (0, 1): "Login", (0, 2): "Key",
        (1, 0): "Planner", (1, 1): "Admin password: [masked]", (1, 2): "[masked]",
        (2, 0): "Admin password:", (2, 1): "", (2, 2): "[masked]",
    }
    held = written(store, elements(store, job))
    assert not any(secret in held for secret in (LOGIN, token, TYPED))


def test_ocr_table_header_marks_no_value_so_both_readings_agree(store, root, fake, world):
    grid = [["Service", "Password"], ["Planner", PLAIN]]
    ocr = Doc()
    ocr.table(grid)
    world.documents[SCREEN] = ocr.json()
    world.word(root / "Widget Design v1.0.docx", {"rId1": SCREEN})
    job, _ = run(store, root, fake)
    decide(store, job, judge("content"))
    transcribe_pictures(store, job, reader(fake), [
        {"id": the_picture(store, job), "kind": "screenshot", "reason": "a credentials screen",
         "labels": ["Service", "Password", PLAIN]}])
    assert queues.person_queue(store, job)["count"] == 0

    sha = hashlib.sha256(SCREEN).hexdigest()
    state = DiagramState(store.directory / job)
    (transcription,) = state.transcriptions()
    assert transcription["checked"] == [3, 3]
    saved = json.loads((state.directory / "ocr" / f"{sha}.json").read_text(encoding="utf-8"))
    assert saved["texts"] == ["Service", "Password", "Planner", PLAIN]
    assert [c["text"] for c in saved["tables"][0]["cells"]] == saved["texts"]
