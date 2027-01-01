"""The probe reads the source itself, and the record is checked against it."""
import pytest

from hive.ingest.document.probe import ProbeError, probe
from hive.ingest.document.record import build
from tests.ingest import builders as b
from tests.ingest import docxbuild as w
from tests.ingest.doclingjson import Doc

BASE = "acme/doc/widget-design@v1.0"
PNG_A, PNG_B = b.PNG + b"a", b.PNG + b"b"


def source(tmp_path, body, **parts):
    return probe(w.docx(tmp_path / "w.docx", body, **parts).read_bytes(), "docx")


def gaps(record):
    return [e for e in record.elements if e["state"] == "gap"]


def test_the_probe_counts_headings_tables_and_accepted_text(tmp_path):
    found = source(tmp_path, "".join([
        w.p("Contents", style="TOCHeading"),
        w.p("Introduction", style="Heading1"),
        w.p("Kept ", w.inserted("and added"), w.deleted("and removed")),
        w.p("Scope", style="Chapter"),
        w.p(style="Heading2"),
        "<w:sdt><w:sdtContent>" + w.p("Wrapped", style="Heading2") + "</w:sdtContent></w:sdt>",
        w.table([["Name", "Topic"], ["Gear", "WID_Q"]]),
    ]))
    assert [(h.title, h.level) for h in found.headings] == [
        ("Introduction", 1), ("Scope", 1), ("Wrapped", 2)]
    assert found.contents_titles == ("Contents",)
    assert "Kept and added" in found.paragraphs
    assert not any("removed" in p for p in found.paragraphs)
    assert found.tables == ((("Name", "Topic"), ("Gear", "WID_Q")),)


def faithful(body_texts=("Intro words.",)) -> Doc:
    doc = Doc()
    doc.heading("1 Introduction")
    for text in body_texts:
        doc.text(text)
    return doc


def test_a_faithful_record_has_no_gap_and_takes_the_title_from_the_source(tmp_path):
    found = source(tmp_path, w.p("Introduction", style="Heading1") + w.p("Intro words.")
                   + w.table([["Name", "Topic"], ["Gear", "WID_Q"]]),
                   header=w.p("ACME confidential"))
    doc = faithful()
    doc.table([["Name", "Topic"], ["Gear", "WID_Q"]])
    doc.text("ACME confidential", parent=doc.furniture(), layer="furniture")
    record = build(doc.json(), BASE, "docx", found)
    assert gaps(record) == []
    assert [(s["title"], s["number"]) for s in record.sections] == [("Introduction", "1")]
    assert record.checked == {"sections": [1, 1], "table rows": [2, 2], "paragraphs": [6, 6],
                              "footnotes and endnotes": [0, 0], "figures": [0, 0]}


def test_the_contents_title_is_text_and_not_a_section(tmp_path):
    found = source(tmp_path, w.p("Contents", style="TOCHeading")
                   + w.p("Introduction", style="Heading1") + w.p("Intro words."))
    doc = Doc()
    doc.heading("Contents")
    doc.heading("Introduction")
    doc.text("Intro words.")
    record = build(doc.json(), BASE, "docx", found)
    assert [s["id"] for s in record.sections] == ["introduction"]
    assert "Contents" in record.markdown and gaps(record) == []


@pytest.mark.parametrize(("damage", "kind", "missing"), [
    (lambda d: d.table([["Name", "Topic"], ["Gear", "WID_ Q"]]), "table row", "Gear | WID_Q"),
    (lambda d: d.table([["Name", "Topic"]]), "table row", "Gear | WID_Q"),
    (lambda d: None, "table row", "Name | Topic"),
])
def test_a_row_the_reader_damaged_or_lost_is_a_gap(tmp_path, damage, kind, missing):
    found = source(tmp_path, w.p("Introduction", style="Heading1") + w.p("Intro words.")
                   + w.table([["Name", "Topic"], ["Gear", "WID_Q"]]))
    doc = faithful()
    damage(doc)
    record = build(doc.json(), BASE, "docx", found)
    assert missing in [g["text"] for g in gaps(record) if g["kind"] == kind]
    assert record.checked["table rows"][0] < record.checked["table rows"][1]


def test_a_lost_heading_paragraph_and_header_line_are_gaps(tmp_path):
    found = source(tmp_path, w.p("Introduction", style="Heading1") + w.p("Intro words.")
                   + w.p("Details", style="Heading2") + w.p("Never read."),
                   footer=w.p("Footer line"))
    record = build(faithful().json(), BASE, "docx", found)
    assert [(g["kind"], g["text"]) for g in gaps(record)] == [
        ("section", "Details"), ("paragraph", "Details"), ("paragraph", "Never read."),
        ("page footer", "Footer line")]
    assert record.checked["sections"] == [1, 2]


def test_a_fallback_copy_of_a_picture_is_listed_as_left_out(tmp_path):
    found = source(tmp_path, w.p(w.twice("rId1")) + w.p(w.blip("rId2")),
                   media={"rId1": PNG_A, "rId2": PNG_B})
    assert [(f.media, f.fallback) for f in found.figures] == [
        ("word/media/rId1.png", False), ("word/media/rId1.png", True),
        ("word/media/rId2.png", False)]
    doc = Doc()
    doc.picture(b"one")
    doc.picture(b"two")
    record = build(doc.json(), BASE, "docx", found)
    figures = [e for e in record.elements if e["kind"] == "figure"]
    assert [e["state"] for e in figures] == ["gap", "gap", "left out"]
    assert "fallback copy" in figures[2]["reason"] and figures[2]["actor"] == "code"
    assert figures[2]["source"] == "word/media/rId1.png"
    assert [f["source"]["part"] for f in record.figures] == [
        "word/media/rId1.png", "word/media/rId2.png"]
    assert record.checked["figures"] == [3, 3]


def test_a_picture_the_reader_did_not_return_is_a_gap(tmp_path):
    found = source(tmp_path, w.p(w.blip("rId1")) + w.p(w.blip("rId2")),
                   media={"rId1": PNG_A, "rId2": PNG_B})
    doc = Doc()
    doc.picture(b"one")
    record = build(doc.json(), BASE, "docx", found)
    lost = [g for g in gaps(record) if g["kind"] == "missing figure"]
    assert len(lost) == 1 and "2 pictures" in lost[0]["reason"]
    # Which of the two is missing is not known, so neither is claimed.
    assert "source" not in record.figures[0]
    assert record.checked["figures"] == [1, 2]


def test_slides_are_checked_and_their_footers_are_listed(tmp_path):
    path = w.pptx(tmp_path / "w.pptx", [
        w.shape("Widget Flow", "title") + w.shape("Gear sends to Cog")
        + w.shape("Page 4", "sldNum"),
        w.shape("Lost words"),
    ])
    found = probe(path.read_bytes(), "pptx")
    doc = Doc()
    slide = doc.group("chapter", "slide-0")
    doc.text("Widget Flow", "title", slide)
    doc.text("Gear sends to Cog", parent=slide)
    record = build(doc.json(), BASE, "pptx", found)
    assert [g["text"] for g in gaps(record)] == ["Lost words"]
    (skipped,) = [e for e in record.elements if e["state"] == "left out"]
    assert skipped["text"] == "Page 4" and "placeholder" in skipped["reason"]


def test_a_pdf_page_that_gave_nothing_is_a_gap(tmp_path):
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=72, height=72)
    with (tmp_path / "w.pdf").open("wb") as handle:
        writer.write(handle)
    found = probe((tmp_path / "w.pdf").read_bytes(), "pdf")
    assert found.pages == 3
    doc = Doc()
    doc.text("page one", page=1)
    doc.text("7", "page_footer", doc.d["furniture"], "furniture", page=3)
    record = build(doc.json(), BASE, "pdf", found)
    assert [g["reason"] for g in gaps(record)] == ["nothing was read from page 2"]
    assert record.checked["pages"] == [2, 3]


def test_html_text_the_reader_dropped_is_a_gap():
    page = (b"<!doctype html><html><head><title>t</title><style>p{}</style></head><body>"
            b"<h1>Widgets</h1><p>Intro with <b>WID_GET</b> inline.</p><script>x()</script>"
            b"<p>Dropped &amp; gone</p></body></html>")
    doc = Doc()
    doc.text("Widgets", "title")
    line = doc.group("inline")
    for piece in ("Intro with ", "WID_GET ", "inline."):
        doc.text(piece, parent=line)
    record = build(doc.json(), BASE, "html", probe(page, "html"))
    assert [g["text"] for g in gaps(record)] == ["Dropped & gone"]


MARKDOWN = b"""# Widgets

Intro with `WID_GET` and *stress*, ~~old~~ words<!-- unseen -->.

| Name | Topic |
|------|-------|
| Gear | WID\\|Q<br>x |

```
#set($x = 1)
```

<div>raw block</div>

![flow](flow.png)
"""


def test_a_markdown_source_is_counted_as_it_is_shown():
    found = probe(MARKDOWN, "markdown")
    assert [(h.title, h.level) for h in found.headings] == [("Widgets", 1)]
    assert found.tables == ((("Name", "Topic"), ("Gear", "WID|Q<br>x")),)
    assert found.paragraphs == (
        "Widgets", "Intro with WID_GET and stress, old words.", "#set($x = 1)", "raw block",
        "flow")
    assert [f.media for f in found.figures] == ["flow.png"]


def test_what_the_reader_dropped_from_markdown_is_a_gap():
    doc = Doc()
    doc.text("Widgets", "title")
    record = build(doc.json(), BASE, "markdown", probe(MARKDOWN, "markdown"))
    assert [g["kind"] for g in gaps(record)] == [
        "table row", "table row", "paragraph", "paragraph", "paragraph", "paragraph",
        "missing figure"]
    assert record.checked["sections"] == [1, 1]


def test_every_line_of_a_plain_text_file_is_checked():
    source = "# not a heading\n\n  WID_ORD_Q *kept*  \nlost line\n".encode("utf-16")
    doc = Doc()
    doc.text("# not a heading\n\n  WID_ORD_Q *kept*", "code")
    record = build(doc.json(), BASE, "text", probe(source, "text"))
    assert [g["text"] for g in gaps(record)] == ["lost line"]
    assert record.checked == {"paragraphs": [2, 3]}
    assert record.sections == []


@pytest.mark.parametrize("fmt", ["docx", "pptx", "pdf"])
def test_a_source_that_cannot_be_probed_is_not_recorded(fmt):
    with pytest.raises(ProbeError):
        probe(b"PK\x03\x04 not really", fmt)


def test_a_part_that_declares_entities_is_refused(tmp_path):
    path = w.docx(tmp_path / "w.docx", w.p("x"))
    import zipfile

    with zipfile.ZipFile(path) as package:
        parts = {n: package.read(n) for n in package.namelist()}
    parts["word/document.xml"] = (b'<!DOCTYPE d [<!ENTITY a "aaaa">]>'
                                  + parts["word/document.xml"])
    with pytest.raises(ProbeError, match="document type"):
        probe(b.zip_file(tmp_path / "bomb.docx", parts).read_bytes(), "docx")


def _repackaged(tmp_path, change):
    import zipfile

    path = w.docx(tmp_path / "w.docx", w.p("Introduction", style="Heading1"))
    with zipfile.ZipFile(path) as package:
        parts = {n: package.read(n) for n in package.namelist()}
    return b.zip_file(tmp_path / "changed.docx", change(parts)).read_bytes()


def test_the_main_part_is_found_through_the_package_relations(tmp_path):
    def rename(parts):
        parts["word/document2.xml"] = parts.pop("word/document.xml")
        parts["word/_rels/document2.xml.rels"] = parts.pop("word/_rels/document.xml.rels")
        parts["_rels/.rels"] = (
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            b'relationships/officeDocument" Target="/word/document2.xml"/></Relationships>')
        return parts

    found = probe(_repackaged(tmp_path, rename), "docx")
    assert [h.title for h in found.headings] == ["Introduction"]


def test_a_strict_package_is_counted_like_any_other(tmp_path):
    def strict(parts):
        for name in ("word/document.xml", "word/styles.xml"):
            parts[name] = parts[name].replace(
                b"http://schemas.openxmlformats.org/wordprocessingml/2006/main",
                b"http://purl.oclc.org/ooxml/wordprocessingml/main")
        return parts

    found = probe(_repackaged(tmp_path, strict), "docx")
    assert [h.title for h in found.headings] == ["Introduction"]


SYMBOL = '<w:r><w:sym w:font="Wingdings" w:char="F0E0"/></w:r>'


@pytest.mark.parametrize("shown", ["", "→", ""])
def test_a_symbol_may_be_written_any_way_the_reader_likes(tmp_path, shown):
    line = w.p("From A ", SYMBOL, " to B")
    found = source(tmp_path, w.p("Flow ", SYMBOL, " out", style="Heading1") + line
                   + w.table([["x"], ["y"]]).replace(w.tc("y"), w.tc(line)))
    doc = Doc()
    doc.heading(f"1 Flow {shown} out")
    doc.text(f"From A {shown} to B")
    doc.table([["x"], [f"From A {shown} to B"]])
    record = build(doc.json(), BASE, "docx", found)
    assert gaps(record) == []
    assert record.sections[0]["number"] == "1"


def test_a_symbol_does_not_excuse_the_text_around_it(tmp_path):
    found = source(tmp_path, w.p("From A ", SYMBOL, " to B"))
    doc = Doc()
    doc.text("From A ")
    (gap,) = gaps(build(doc.json(), BASE, "docx", found))
    assert "From A" in gap["text"] and "" not in gap["text"]


def test_a_boxed_text_that_the_reader_returned_as_paragraphs_is_not_lost(tmp_path):
    found = source(tmp_path, "<w:tbl><w:tr>" + w.tc("first line", "WID_Q line") + "</w:tr></w:tbl>")
    doc = Doc()
    doc.text("first line", "code")
    doc.text("WID_Q line", "code")
    record = build(doc.json(), BASE, "docx", found)
    assert gaps(record) == [] and record.checked["table rows"] == [1, 1]
    damaged = Doc()
    damaged.text("first line")
    damaged.text("WID_ Q line")
    record = build(damaged.json(), BASE, "docx", found)
    assert [g["kind"] for g in gaps(record)] == ["table row"]


def test_tables_that_come_back_in_another_order_are_still_matched_row_for_row(tmp_path):
    found = source(tmp_path, w.table([["a", "b"], ["1", "2"]]) + w.table([["c", "d"], ["3", "4"]]))
    doc = Doc()
    doc.table([["c", "d"], ["3", "4"]])
    doc.table([["a", "b"], ["1", "2"]])
    assert gaps(build(doc.json(), BASE, "docx", found)) == []


def test_one_row_of_the_record_answers_for_one_row_of_the_source(tmp_path):
    found = source(tmp_path, w.table([["a", "b"], ["1", "2"], ["1", "2"]]))
    doc = Doc()
    doc.table([["a", "b"], ["1", "2"]])
    record = build(doc.json(), BASE, "docx", found)
    assert [g["text"] for g in gaps(record)] == ["1 | 2"]
    assert record.checked["table rows"] == [2, 3]


def noted(tmp_path):
    """A Word file whose footnote and endnote each hold a rule, in two sections."""
    return source(
        tmp_path,
        w.p("Retries", style="Heading1") + w.p("A call may fail.", w.ref("footnote", 1))
        + w.p("Timeouts", style="Heading1")
        + w.table([["Name"], ["Gear"]]).replace(
            "</w:p></w:tc></w:tr></w:tbl>", w.ref("endnote", 1) + "</w:p></w:tc></w:tr></w:tbl>")
        + w.p("Limits", style="Heading1") + w.p("No notes here."),
        footnotes=w.note("footnote", 1, "The retry limit is 5."),
        endnotes=w.note("endnote", 1, "The timeout is 30 seconds."))


def noted_reading(*notes: str) -> Doc:
    """As Docling 2.156.0 returns it: every note after the body, on the furniture layer."""
    doc = Doc()
    doc.heading("Retries")
    doc.text("A call may fail.")
    doc.heading("Timeouts")
    doc.table([["Name"], ["Gear"]])
    doc.heading("Limits")
    doc.text("No notes here.")
    for text in notes:
        doc.text(text, "footnote", layer="furniture")
    return doc


def test_footnotes_and_endnotes_are_recorded_in_the_section_that_refers_to_them(tmp_path):
    reading = noted_reading("The retry limit is 5.", "The timeout is 30 seconds.")
    record = build(reading.json(), BASE, "docx", noted(tmp_path))
    kept = [(e["kind"], e["state"], e["section"]) for e in record.elements
            if e["kind"] in ("footnote", "endnote")]
    assert kept == [("footnote", "recorded", "retries"), ("endnote", "recorded", "timeouts")]
    retries, timeouts, limits = record.markdown.split("\n## ")
    assert "> Footnote: The retry limit is 5." in retries
    assert "> Endnote: The timeout is 30 seconds." in timeouts
    assert "Note" not in limits.replace("No notes here.", "")
    assert [e for e in record.elements if e["state"] != "recorded"] == []
    assert record.checked["footnotes and endnotes"] == [2, 2]


def test_a_footnote_the_reader_dropped_is_a_gap(tmp_path):
    record = build(noted_reading("The timeout is 30 seconds.").json(), BASE, "docx",
                   noted(tmp_path))
    (gap,) = gaps(record)
    assert (gap["kind"], gap["text"]) == ("footnote", "The retry limit is 5.")
    assert record.checked["footnotes and endnotes"] == [1, 2]


def test_a_note_follows_its_paragraph_into_a_section_the_source_does_not_count(tmp_path):
    # The Title style has no outline level, and Docling still opens a section for it.
    found = source(tmp_path, w.p("Widget Design") + w.p("Cover claim.", w.ref("footnote", 1))
                   + w.p("Scope", style="Heading1") + w.p("Scope words."),
                   footnotes=w.note("footnote", 1, "Draft until signed."))
    doc = Doc()
    doc.text("Widget Design", "title")
    doc.text("Cover claim.")
    doc.heading("Scope")
    doc.text("Scope words.")
    doc.text("Draft until signed.", "footnote", layer="furniture")
    record = build(doc.json(), BASE, "docx", found)
    (kept,) = [e for e in record.elements if e["kind"] == "footnote"]
    assert kept["section"] == "widget-design"
    assert record.markdown.index("Draft until signed.") < record.markdown.index("## Scope")


def test_a_footnote_with_a_link_stays_one_note(tmp_path):
    found = source(tmp_path, w.p("Claim.", w.ref("footnote", 1)),
                   footnotes=w.note("footnote", 1, "See the widget guide for the limit."))
    doc = Doc()
    doc.text("Claim.")
    runs = doc.group("inline", layer="furniture")
    for piece in ("See the ", "widget guide", " for the limit."):
        doc.text(piece, "footnote", runs, layer="furniture")
    record = build(doc.json(), BASE, "docx", found)
    (kept,) = [e for e in record.elements if e["kind"] == "footnote"]
    assert (kept["state"], kept["section"]) == ("recorded", "front-matter")
    assert "> Footnote: See the widget guide for the limit." in record.markdown
    assert gaps(record) == []


def test_a_note_that_nothing_refers_to_is_left_out_with_that_reason(tmp_path):
    found = source(tmp_path, w.p("Claim."), footnotes=w.note("footnote", 7, "Orphaned rule."))
    doc = Doc()
    doc.text("Claim.")
    doc.text("Orphaned rule.", "footnote", layer="furniture")
    record = build(doc.json(), BASE, "docx", found)
    (out,) = [e for e in record.elements if e["state"] != "recorded"]
    assert (out["kind"], out["state"], out["actor"]) == ("footnote", "left out", "code")
    assert out["text"] == "Orphaned rule." and "refers to" in out["reason"]
    assert "Orphaned rule." not in record.markdown


def test_a_note_the_reader_cut_short_is_kept_and_the_whole_note_is_a_gap(tmp_path):
    found = source(tmp_path, w.p("Claim.", w.ref("footnote", 1)),
                   footnotes=w.note("footnote", 1, "The limit is 5 unless the queue is full."))
    doc = Doc()
    doc.text("Claim.")
    doc.text("The limit is 5", "footnote", layer="furniture")
    record = build(doc.json(), BASE, "docx", found)
    assert "> Footnote, section not known: The limit is 5" in record.markdown
    (gap,) = gaps(record)
    assert gap["text"] == "The limit is 5 unless the queue is full."


def test_a_picture_in_a_footnote_that_the_reader_drops_is_a_gap(tmp_path):
    found = source(tmp_path, w.p("Claim.", w.ref("footnote", 1)),
                   footnotes=f'<w:footnote w:id="1"><w:p>{w.blip("rId1")}</w:p></w:footnote>',
                   note_media={"rId1": PNG_A})
    doc = Doc()
    doc.text("Claim.")
    record = build(doc.json(), BASE, "docx", found)
    (lost,) = gaps(record)
    assert (lost["kind"], lost["source"]) == ("figure", "word/media/rId1.png")
