"""The document record built from a DoclingDocument, with no source file to compare against."""
import hashlib

import pytest

from hive.ingest import ledger
from hive.ingest.document.probe import Heading, Probe
from hive.ingest.document.record import build
from tests.ingest.doclingjson import Doc

BASE = "acme/doc/widget-design@v1.0"


def of(doc: Doc, fmt: str = "docx", probe=None):
    return build(doc.json(), BASE, fmt, probe)


def elements(record, **wanted):
    return [e for e in record.elements if all(e.get(k) == v for k, v in wanted.items())]


def test_section_ids_come_from_the_heading_text_and_keep_the_number_shown():
    doc = Doc()
    doc.text("Cover line.")
    doc.heading("1 List of Widgets")
    doc.heading("2.1 Purpose & Scope", level=2)
    doc.heading("3. Zürich Flow")
    doc.heading("2030 Roadmap")
    record = of(doc, "pdf")
    assert [(s["id"], s["number"], s["title"], s["level"]) for s in record.sections] == [
        ("list-of-widgets", "1", "List of Widgets", 1),
        ("purpose-and-scope", "2.1", "Purpose & Scope", 2),
        ("zürich-flow", "3", "Zürich Flow", 1),
        ("2030-roadmap", "", "2030 Roadmap", 1),
    ]
    assert record.sections[1]["parent"] == "list-of-widgets"
    assert record.sections[0]["cite"] == f"{BASE}#list-of-widgets"
    (cover,) = elements(record, kind="text")
    assert (cover["section"], cover["state"]) == ("front-matter", "recorded")


@pytest.mark.parametrize("unlisted", ["Widget Overview", "Overview"])
def test_a_heading_the_source_does_not_list_costs_no_other_heading_its_match(unlisted):
    source = Probe(headings=tuple(Heading(t, 1) for t in ("Introduction", "Scope", "Overview")))
    doc = Doc()
    doc.text(unlisted, "title")
    for shown in ("1 Introduction", "2 Scope", "3 Overview"):
        doc.heading(shown)
    record = of(doc, probe=source)
    assert [(s["title"], s["number"]) for s in record.sections] == [
        (unlisted, ""), ("Introduction", "1"), ("Scope", "2"), ("Overview", "3")]
    assert elements(record, state="gap") == []
    assert record.checked["sections"] == [3, 3]


@pytest.mark.parametrize(("source", "shown", "expected"), [
    ("1. Introduction", "1. Introduction", ("introduction", "1")),
    ("Scope", "A.1 Scope", ("scope", "A.1")),
    ("Scope", "(iv) Scope", ("scope", "(iv)")),
    ("Roadmap", "2.1 Widget Roadmap", ("widget-roadmap", "2.1")),
])
def test_a_section_id_never_holds_the_number_of_its_heading(source, shown, expected):
    doc = Doc()
    doc.heading(shown)
    (section,) = of(doc, probe=Probe(headings=(Heading(source, 1),))).sections
    assert (section["id"], section["number"]) == expected


def test_two_sections_with_one_name_stay_apart_and_never_take_a_table_id():
    doc = Doc()
    for chapter in ("Intake", "Dispatch", "Dispatch"):
        doc.heading(chapter)
        doc.heading("Purpose", level=2)
    doc.heading("T1")
    doc.heading("Fig01")
    doc.heading("???")
    assert [s["id"] for s in of(doc).sections] == [
        "intake", "purpose", "dispatch", "dispatch.purpose", "dispatch-2", "dispatch-2.purpose",
        "s-t1", "s-fig01", "untitled"]


def test_every_table_row_has_an_id_and_its_cells_verbatim():
    doc = Doc()
    doc.heading("Inventory")
    doc.table([["Name", "Topic", "Topic", ""],
               ["Gear", "WID_ORD_GEAR_{ORG}_Q", "b", "x|y"],
               ["Cog\nwheel", "", "", ""]])
    doc.table([["boxed note"]])
    record = of(doc)
    assert [(t["id"], t["section"], t["rows"], t["columns"]) for t in record.tables] == [
        ("t1", "inventory", 2, ["Name", "Topic", "Topic", ""]),
        ("t2", "inventory", 0, ["boxed note"])]
    assert [r["id"] for r in record.rows] == [f"{BASE}#t1.r1", f"{BASE}#t1.r2"]
    assert record.rows[0]["cells"] == ["Gear", "WID_ORD_GEAR_{ORG}_Q", "b", "x|y"]
    assert record.rows[0]["fields"] == {
        "Name": "Gear", "Topic": "WID_ORD_GEAR_{ORG}_Q", "Topic (2)": "b", "column 4": "x|y"}
    assert record.rows[1]["cells"][0] == "Cog\nwheel"
    assert [e["id"].partition("#")[2] for e in elements(record, kind="table row")] == [
        "t1.r1", "t1.r2"]
    assert len(elements(record, kind="column row", state="recorded")) == 2
    assert "| t1.r1 | Gear | WID_ORD_GEAR_{ORG}_Q | b | x\\|y |" in record.markdown
    assert "| t1.r2 | Cog wheel |" in record.markdown
    assert "boxed note" in record.markdown


def test_what_a_cell_holds_is_not_repeated_but_its_picture_is_a_figure():
    doc = Doc()
    table = doc.table([["Name"], ["Gear"]])
    rich = doc.group("unspecified", parent=table)
    doc.text("Gear", parent=rich)
    doc.picture(b"in-a-cell", parent=rich)
    record = of(doc)
    assert elements(record, kind="text") == []
    assert [f["id"] for f in record.figures] == ["fig01"]
    assert record.markdown.count("Gear") == 1


def test_every_figure_has_a_state_and_keeps_its_picture_identity():
    doc = Doc()
    doc.heading("Landscape")
    pic = doc.picture(b"pixels", (640, 480), caption="Figure 1: widgets")
    doc.text("WIDGET HUB", parent=pic)
    doc.picture(None)
    record = of(doc)
    first, second = record.figures
    assert (first["id"], first["section"], first["state"]) == ("fig01", "landscape", "gap")
    assert first["caption"] == "Figure 1: widgets"
    assert first["text"] == ["WIDGET HUB"]
    assert first["image"] == {"sha256": hashlib.sha256(b"pixels").hexdigest(), "width": 640,
                              "height": 480, "mimetype": "image/png"}
    assert "not read" in first["reason"]
    assert (second["state"], second["image"]) == ("gap", None)
    assert len(elements(record, kind="figure")) == 2
    assert "[[figure fig01]]" in record.markdown
    assert "Figure 1: widgets" in record.markdown and "WIDGET HUB" in record.markdown


def test_furniture_is_left_out_by_code_and_listed_whole():
    doc = Doc()
    header = doc.furniture("page header")
    doc.picture(b"logo", parent=header, layer="furniture")
    doc.text("Last changed: 01/02/2030", parent=header, layer="furniture")
    footer = doc.furniture("page footer")
    doc.table([["Owner", "Date"], ["Ops", "2030-02-01"]], parent=footer, layer="furniture")
    doc.text("7", "page_footer", parent=doc.d["furniture"], layer="furniture")
    doc.text("Body text.")
    record = of(doc)
    out = elements(record, state="left out")
    assert [(e["kind"], e["actor"]) for e in out] == [
        ("picture", "code"), ("text", "code"), ("table", "code"), ("page footer", "code")]
    assert all("furniture" in e["reason"] for e in out)
    assert all("section" not in e for e in out)
    assert "page header" in out[0]["reason"] and "page footer" in out[2]["reason"]
    assert out[0]["sha256"] == hashlib.sha256(b"logo").hexdigest()
    assert out[1]["text"] == "Last changed: 01/02/2030"
    assert out[2]["text"] == "Owner | Date\nOps | 2030-02-01"
    assert record.figures == [] and record.tables == [] and record.rows == []
    assert "Last changed" not in record.markdown


def test_page_furniture_inside_the_body_belongs_to_no_section():
    doc = Doc()
    doc.heading("Purpose")
    footer = doc.group("section", "page footer", layer="furniture")
    doc.text("stale line", parent=footer, layer="furniture")
    doc.text("Body text.")
    record = of(doc, probe=Probe(headings=(Heading("Purpose", 1), Heading("Lost", 1))))
    (out,) = elements(record, state="left out")
    (lost,) = elements(record, state="gap")
    assert "section" not in out and "section" not in lost
    assert elements(record, kind="text", state="recorded")[0]["section"] == "purpose"


def test_a_slide_title_gives_its_number_to_the_record_and_not_to_the_id():
    doc = Doc()
    doc.text("2.1 Widget Flow", "title", doc.group("chapter", "slide-0"))
    (section,) = of(doc, "pptx").sections
    assert (section["id"], section["number"]) == ("widget-flow", "2.1")


def test_hidden_content_is_listed_and_speaker_notes_are_recorded():
    doc = Doc()
    doc.text("secret draft line", layer="invisible")
    doc.picture(b"blank", layer="invisible")
    doc.text("say this aloud", layer="notes")
    record = of(doc, "pptx")
    (hidden,) = elements(record, state="left out")
    assert hidden["text"] == "secret draft line" and "invisible" in hidden["reason"]
    (figure,) = record.figures
    assert figure["state"] == "gap" and "invisible" in figure["reason"]
    (note,) = elements(record, kind="speaker note")
    assert note["state"] == "recorded"
    assert "> Speaker note: say this aloud" in record.markdown
    assert "secret draft" not in record.markdown


@pytest.mark.parametrize("fmt", ["docx", "pptx"])
def test_a_review_comment_is_not_recorded_as_a_speaker_note(fmt):
    doc = Doc()
    comment = doc.group("comment_section", "comment-0", layer="notes")
    doc.text("[author: Reviewer]: should this be 250?", parent=comment, layer="notes")
    record = of(doc, fmt)
    (entry,) = elements(record, kind="comment")
    assert entry["state"] == "recorded"
    assert "> Comment: [author: Reviewer]: should this be 250?" in record.markdown
    assert not elements(record, kind="speaker note")
    assert "Speaker note" not in record.markdown


def test_a_word_file_has_no_speaker_notes():
    # Docling puts the XML comments of a Word file on the notes layer, outside a comment group.
    doc = Doc()
    doc.text("generator remark", layer="notes")
    record = of(doc)
    (entry,) = elements(record, state="recorded")
    assert entry["kind"] == "comment"
    assert "> Comment: generator remark" in record.markdown


def test_the_runs_of_one_paragraph_are_joined_as_they_were_written():
    doc = Doc()
    line = doc.group("inline")
    for piece in ("Send to WID_", "ORD_GEAR", " now."):
        doc.text(piece, parent=line)
    record = of(doc)
    (paragraph,) = elements(record, kind="text")
    assert "Send to WID_ORD_GEAR now." in record.markdown
    assert paragraph["state"] == "recorded"


def test_lists_and_code_keep_their_shape_and_no_body_line_becomes_a_heading():
    doc = Doc()
    items = doc.group("list")
    doc.text("first", "list_item", items)
    doc.text("#set($x = 1)", "code")
    doc.text("# not a heading")
    markdown = of(doc).markdown
    assert "- first" in markdown
    assert "```\n#set($x = 1)\n```" in markdown
    assert "\\# not a heading" in markdown


def test_each_slide_is_a_section():
    doc = Doc()
    first = doc.group("chapter", "slide-0")
    doc.text("Widget Flow", "title", first)
    doc.text("Gear sends to Cog", parent=first)
    second = doc.group("chapter", "slide-1")
    doc.text("A note on its own", "paragraph", second)
    record = of(doc, "pptx")
    assert [(s["id"], s["slide"], s["title"]) for s in record.sections] == [
        ("widget-flow", 1, "Widget Flow"), ("slide-2", 2, "Slide 2")]
    assert [e["section"] for e in record.elements if e["kind"] in ("text", "paragraph")] == [
        "widget-flow", "slide-2"]


def test_what_the_record_cannot_hold_is_a_gap():
    doc = Doc()
    doc.text("kept")
    doc.d["form_items"].append({"self_ref": "#/form_items/0", "label": "form", "children": [],
                                "content_layer": "body"})
    doc.d["body"]["children"].append({"$ref": "#/form_items/0"})
    doc.d["texts"].append({"self_ref": "#/texts/1", "label": "text", "text": "adrift",
                           "children": [], "content_layer": "body"})
    gaps = elements(of(doc), state="gap")
    assert [g["kind"] for g in gaps] == ["form", "text"]
    assert gaps[1]["text"] == "adrift" and "outside the document tree" in gaps[1]["reason"]


def test_a_document_that_came_back_empty_is_a_gap():
    (gap,) = elements(of(Doc()), state="gap")
    assert "no body content" in gap["reason"]


def test_every_element_has_a_unique_id_and_a_state():
    doc = Doc()
    doc.heading("One")
    doc.text("two")
    doc.table([["a"], ["b"]])
    doc.picture()
    doc.text("foot", parent=doc.furniture(), layer="furniture")
    record = of(doc)
    ledger.verify_elements(record.elements)
    assert len({e["id"] for e in record.elements}) == len(record.elements)
    assert all(e["id"].startswith(f"{BASE}#") for e in record.elements)


@pytest.mark.parametrize(("broken", "message"), [
    ({"id": "a"}, "no known state"),
    ({"id": "a", "state": "left out", "reason": "r"}, "left out without a reason and an actor"),
    ({"id": "a", "state": "gap"}, "gap without a reason"),
])
def test_the_run_stops_when_an_element_has_no_state(broken, message):
    with pytest.raises(ledger.LedgerGateError, match=message):
        ledger.verify_elements([broken])


def test_two_elements_with_one_id_stop_the_run():
    entry = {"id": "a", "state": "recorded"}
    with pytest.raises(ledger.LedgerGateError, match="listed twice"):
        ledger.verify_elements([entry, dict(entry)])


def test_a_text_box_in_a_header_is_still_named_as_the_header():
    doc = Doc()
    box = doc.group("section", "textbox", doc.furniture("page header"), "furniture")
    doc.text("stale line", parent=box, layer="furniture")
    doc.text("body")
    (out,) = elements(of(doc), state="left out")
    assert out["reason"] == "Docling furniture layer (page header, textbox)"


def test_list_items_stay_together_and_keep_their_depth():
    doc = Doc()
    outer = doc.group("list")
    first = doc.text("first", "list_item", outer)
    inner = doc.group("list", parent=first)
    doc.text("deeper", "list_item", inner)
    doc.text("second", "list_item", outer, enumerated=True, marker="2.")
    beside = doc.group("list", parent=outer)
    doc.text("also deeper", "list_item", beside)
    doc.text("After.")
    assert "- first\n  - deeper\n2. second\n  - also deeper\n\nAfter." in of(doc).markdown


@pytest.mark.parametrize("label", ["list_item", "section_header"])
def test_an_item_written_in_several_formats_stays_one_item(label):
    doc = Doc()
    items = doc.group("list")
    item = doc.text("", label, items if label == "list_item" else None, level=1)
    line = doc.group("inline", parent=item)
    for piece in ("Size: ", "ten widgets"):
        doc.text(piece, parent=line)
    record = of(doc)
    (only,) = [e for e in record.elements if e["kind"] in ("list item", "section", "text")]
    assert only["kind"] == ("list item" if label == "list_item" else "section")
    expected = "- Size: ten widgets" if label == "list_item" else "## Size: ten widgets {#size-ten-widgets}"
    assert expected in record.markdown


def test_record_precomputes_text_bytes_and_technical_anchors_without_figure_ocr_noise():
    doc = Doc()
    doc.heading("1 Queue Config")
    doc.text("Call /api/v1/params/save with service.param.depth and ERR::1010.")
    doc.table([["Key", "Value"], ["allowDuplicateScan", "WID_SPROCKET_QUEUE"]])
    pic = doc.picture(b"diagram-bytes")
    doc.text("UNCORROBORATED_OCR_TOKEN", parent=pic)
    record = of(doc)
    assert record.text_bytes == len(record.markdown.encode("utf-8"))
    assert len(record.anchors) <= 8
    assert "/api/v1/params/save" in record.anchors
    assert "service.param.depth" in record.anchors
    assert "ERR::1010" in record.anchors
    assert "WID_SPROCKET_QUEUE" in record.anchors
    assert "UNCORROBORATED_OCR_TOKEN" not in record.anchors
    assert "queue-config" not in record.anchors
