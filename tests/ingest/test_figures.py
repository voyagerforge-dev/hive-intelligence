"""The pictures of a source against the pictures a reader returned: what the reader missed is
detected in the source itself and becomes a figure of the record."""
from hive.ingest.document.probe import probe
from hive.ingest.document.record import build
from tests.ingest import docxbuild as w
from tests.ingest import metabuild as m
from tests.ingest import pictures as p
from tests.ingest.doclingjson import Doc

BASE = "acme/doc/widget-design@v1.0"
EMF_A, EMF_B, EMF_C = (m.emf(m.text(10, 10, words)) for words in ("a", "b", "c"))


def record_of(tmp_path, body, media, doc, **parts):
    data = w.docx(tmp_path / "w.docx", body, media=media, **parts).read_bytes()
    return build(doc.json(), BASE, "docx", probe(data, "docx"))


def vml(rid: str) -> str:
    return f'<w:r><w:pict><v:shape><v:imagedata r:id="{rid}"/></v:shape></w:pict></w:r>'


def missing(record):
    return [e for e in record.elements if e["kind"] == "missing figure"]


def test_a_vml_picture_alone_in_a_table_cell_becomes_a_figure_in_its_section(tmp_path):
    body = (w.p("Introduction", style="Heading1") + w.p(w.blip("rId1"))
            + w.p("Details", style="Heading1")
            + f"<w:tbl><w:tr>{w.tc('Gear')}{w.tc(w.p(vml('rId2')))}</w:tr></w:tbl>"
            + w.p("Summary", style="Heading1") + w.p("Done."))
    doc = Doc()
    doc.heading("Introduction")
    doc.picture(p.RED)
    doc.heading("Details")
    doc.table([["Gear", ""]])
    doc.heading("Summary")
    doc.text("Done.")
    record = record_of(tmp_path, body, {"rId1": p.RED, "rId2": p.GREEN}, doc)
    first, found = record.figures
    assert (found["id"], found["section"], found["state"]) == ("fig02", "details", "gap")
    assert found["source"]["part"] == "word/media/rId2.png" and found["recovered"] is True
    assert "code found it in the source" in found["reason"]
    assert first["source"]["part"] == "word/media/rId1.png"
    assert missing(record) == [] and record.checked["figures"] == [2, 2]
    (element,) = [e for e in record.elements if e["id"].endswith("#fig02")]
    assert (element["kind"], element["state"], element["section"]) == ("figure", "gap", "details")
    assert record.markdown.index("[[figure fig02]]") < record.markdown.index("{#summary}")


def test_the_pixels_say_which_picture_the_reader_returned(tmp_path):
    body = w.p(vml("rId1")) + w.p(w.blip("rId2"))
    doc = Doc()
    doc.picture(p.GREEN)
    record = record_of(tmp_path, body, {"rId1": p.RED, "rId2": p.GREEN}, doc)
    returned, found = record.figures
    assert returned["source"]["part"] == "word/media/rId2.png"
    assert found["source"]["part"] == "word/media/rId1.png" and found["recovered"]


def test_a_picture_the_reader_encoded_anew_still_answers_for_its_source(tmp_path):
    photo = p.image((90, 120, 40), fmt="JPEG")
    doc = Doc()
    doc.picture(p.image((91, 121, 41)))
    record = record_of(tmp_path, w.p(w.blip("rId1")), {"rId1": photo}, doc)
    (figure,) = record.figures
    assert figure["source"]["part"] == "word/media/rId1.png" and "recovered" not in figure


def test_a_drawing_the_reader_rendered_answers_for_no_lost_raster_picture(tmp_path):
    body = w.p(vml("rId1")) + w.p(w.blip("rId2"))
    doc = Doc()
    doc.picture(p.image((1, 2, 3), (640, 360)))
    record = record_of(tmp_path, body, {"rId1": p.RED, "rId2": EMF_A}, doc)
    rendered, found = record.figures
    assert rendered["source"]["part"] == "word/media/rId2.png"
    assert found["source"]["part"] == "word/media/rId1.png" and found["recovered"]
    assert missing(record) == []


def parts_of(record):
    return [f.get("source", {}).get("part") for f in record.figures]


def test_renderings_of_drawings_that_cannot_be_told_apart_are_left_out(tmp_path):
    body = (w.p("Details", style="Heading1") + w.p(w.blip("rId1")) + w.p(w.blip("rId2"))
            + f"<w:tbl><w:tr>{w.tc('Gear')}{w.tc(w.p(vml('rId3')))}</w:tr></w:tbl>")
    doc = Doc()
    doc.heading("Details")
    doc.picture(p.image((1, 2, 3), (640, 360)), caption="Widget flow")
    doc.picture(p.image((4, 5, 6), (640, 360)))
    doc.table([["Gear", ""]])
    record = record_of(tmp_path, body, {"rId1": EMF_A, "rId2": EMF_B, "rId3": EMF_C}, doc)
    assert parts_of(record) == [f"word/media/rId{n}.png" for n in (1, 2, 3)]
    assert all("is not known" in f["reason"] for f in record.figures)
    left = [e for e in record.elements if e["kind"] == "figure" and e["state"] == "left out"]
    assert [(e["actor"], e["reason"]) for e in left] == [
        ("code", "rendering of a drawing that is read from the file")] * 2
    assert not {e["id"] for e in left} & {f["cite"] for f in record.figures}
    assert not any(f"[[figure {e['id'].partition('#')[2]}]]" in record.markdown for e in left)
    assert "Caption: Widget flow" in record.markdown
    assert missing(record) == [] and record.checked["figures"] == [3, 3]
    assert record.mixed_places == 0


def test_renderings_stay_where_the_place_also_holds_a_raster_picture(tmp_path):
    body = w.p(w.blip("rId1")) + w.p(w.blip("rId2")) + w.p(vml("rId3"))
    doc = Doc()
    doc.picture(p.image((1, 2, 3), (640, 360)))
    record = record_of(tmp_path, body, {"rId1": EMF_A, "rId2": EMF_B, "rId3": p.RED}, doc)
    rendered, *found = record.figures
    assert "source" not in rendered and "recovered" not in rendered
    assert sorted(f["source"]["part"] for f in found) == [
        f"word/media/rId{n}.png" for n in (1, 2, 3)]
    assert not [e for e in record.elements if e["state"] == "left out"]
    assert record.mixed_places == 1


def test_a_drawing_lost_under_one_heading_leaves_the_others_paired(tmp_path):
    body = (w.p("Introduction", style="Heading1") + w.p(w.blip("rId1"))
            + w.p("Details", style="Heading1")
            + f"<w:tbl><w:tr>{w.tc('Gear')}{w.tc(w.p(vml('rId2')))}</w:tr></w:tbl>"
            + w.p("Summary", style="Heading1") + w.p(w.blip("rId3")))
    doc = Doc()
    doc.heading("Introduction")
    doc.picture(p.image((1, 2, 3), (640, 360)))
    doc.heading("Details")
    doc.table([["Gear", ""]])
    doc.heading("Summary")
    doc.picture(p.image((4, 5, 6), (640, 360)))
    record = record_of(tmp_path, body, {"rId1": EMF_A, "rId2": EMF_B, "rId3": EMF_C}, doc)
    first, last, lost = record.figures
    assert parts_of(record) == [
        "word/media/rId1.png", "word/media/rId3.png", "word/media/rId2.png"]
    assert "recovered" not in first and "recovered" not in last
    assert (lost["section"], lost["recovered"]) == ("details", True)
    assert missing(record) == []


def test_a_raster_picture_between_two_drawings_says_which_one_is_lost(tmp_path):
    body = w.p(w.blip("rId1")) + w.p(w.blip("rId2")) + w.p(vml("rId3"))
    doc = Doc()
    doc.picture(p.image((1, 2, 3), (640, 360)))
    doc.picture(p.RED)
    record = record_of(tmp_path, body, {"rId1": EMF_A, "rId2": p.RED, "rId3": EMF_B}, doc)
    assert parts_of(record) == [
        "word/media/rId1.png", "word/media/rId2.png", "word/media/rId3.png"]
    assert [f.get("recovered", False) for f in record.figures] == [False, False, True]


def test_a_chart_the_reader_dropped_stays_a_gap(tmp_path):
    chart = ('<w:r><w:drawing><a:graphicData uri="http://schemas.openxmlformats.org/'
             'drawingml/2006/chart"/></w:drawing></w:r>')
    record = record_of(tmp_path, w.p(chart), {}, Doc())
    (gap,) = missing(record)
    assert "chart" in gap["reason"] and record.figures == []


def test_a_lost_slide_picture_lands_on_its_slide(tmp_path):
    from tests.ingest import slidebuild as s

    data = s.deck(tmp_path / "d.pptx", [s.sp(2, (1, 1, 20, 5), "One", placeholder="title"),
                                        s.sp(2, (1, 1, 20, 5), "Two", placeholder="title")
                                        + s.pic(3, (5, 10, 20, 10), "img")],
                  media={"img": p.RED}).read_bytes()
    doc = Doc()
    for number, title in enumerate(("One", "Two")):
        doc.text(title, "title", doc.group("chapter", f"slide-{number}"))
    record = build(doc.json(), BASE, "pptx", probe(data, "pptx"))
    (found,) = record.figures
    assert (found["section"], found["recovered"]) == ("two", True)


def test_slides_are_numbered_as_the_presentation_shows_them(tmp_path):
    from tests.ingest import slidebuild as s

    def titled(words):
        return s.sp(2, (1, 1, 20, 5), words, placeholder="title")

    data = s.deck(tmp_path / "d.pptx",
                  [titled("Two") + s.pic(3, (5, 10, 20, 10), "img"), titled("One"),
                   titled("Removed")],
                  media={"img": p.RED}, order=[2, 1],
                  notes={2: "Say this aloud", 3: "Old remark"}).read_bytes()
    doc = Doc()
    for number, title in enumerate(("One", "Two")):
        doc.text(title, "title", doc.group("chapter", f"slide-{number}"))
    record = build(doc.json(), BASE, "pptx", probe(data, "pptx"))
    (found,) = record.figures
    assert (found["section"], found["recovered"]) == ("two", True)
    assert [e["text"] for e in record.elements if e["kind"] == "paragraph"] == ["Say this aloud"]
