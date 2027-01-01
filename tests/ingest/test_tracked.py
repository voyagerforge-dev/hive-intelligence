"""Tracked changes of a Word file: in the record as CriticMarkup, counted, and never lost."""
import io
import json
import re
import zipfile
from xml.etree import ElementTree

import pytest
import yaml

from hive.ingest import ledger
from hive.ingest.docling import DoclingReader, DoclingServe, LocalDocling
from hive.ingest.document.extract import extract_documents
from hive.ingest.document.probe import ProbeError, probe
from hive.ingest.document.record import build
from hive.ingest.document.text import SYMBOL
from hive.ingest.document.tracked import mark
from hive.ingest.extraction import list_elements
from hive.ingest.jobs import JobStore
from hive.ingest.scan import scan_folder
from hive.ingest.summary import coverage
from tests.ingest import builders as b
from tests.ingest import docxbuild as w
from tests.ingest.docxread import read
from tests.ingest.fake_docling import FakeServe, serving

BASE = "acme/doc/widget-design@v1.0"
_RESERVED = re.compile("[\U00100000-\U0010FFFD]")
_DELETIONS = re.compile(r"\{--.*?--\}", re.DOTALL)


def data(tmp_path, body, **parts) -> bytes:
    return w.docx(tmp_path / "w.docx", body, **parts).read_bytes()


def recorded(tmp_path, body, damage=None, **parts):
    """The record of a synthetic file, read as Docling reads what it is sent."""
    source = data(tmp_path, body, **parts)
    marked = mark(source)
    document = read(marked.data)
    if damage:
        damage(document)
    return build(document, BASE, "docx", probe(source, "docx"), (), marked.tracked)


def changes(record, **wanted):
    return [e for e in record.elements if e["kind"] == "tracked change"
            and all(e.get(k) == v for k, v in wanted.items())]


def gaps(record):
    return [e for e in record.elements if e["state"] == "gap"]


def everything(record) -> str:
    return json.dumps([record.sections, record.tables, record.rows, record.figures,
                       record.elements, record.markdown], ensure_ascii=False)


def plain(record) -> str:
    """All of a record with its deletions taken out."""
    return _DELETIONS.sub("", everything(record))


def test_a_file_without_tracked_changes_is_sent_as_it_is(tmp_path):
    source = data(tmp_path, w.p("Intro words."))
    marked = mark(source)
    assert marked.data == source and marked.tracked.changes == ()


def test_each_change_keeps_its_kind_author_and_date(tmp_path):
    body = w.p("Kept ", w.change("ins", 1, "added "),
               w.change("del", 2, "removed ", author="Bo", date="2030-02-03T00:00:00Z"),
               w.change("ins", 3, "unsigned", author=None, date=None))
    record = recorded(tmp_path, body)
    assert "Kept {++added ++}{--removed --}{++unsigned++}" in record.markdown
    assert [(c["change"], c.get("author"), c.get("date"), c["state"]) for c in changes(record)] == [
        ("inserted", "Ada", "2030-01-02T03:04:05Z", "recorded"),
        ("deleted", "Bo", "2030-02-03T00:00:00Z", "recorded"),
        ("inserted", None, None, "recorded")]
    assert [c["text"] for c in changes(record)] == ["{++added ++}", "{--removed --}",
                                                    "{++unsigned++}"]
    assert [c["id"] for c in changes(record)] == [f"{BASE}#chg-{n}" for n in (1, 2, 3)]
    assert gaps(record) == []
    ledger.verify_elements(record.elements)


def test_the_runs_of_one_change_are_one_span(tmp_path):
    runs = ('<w:r><w:delText xml:space="preserve">old </w:delText></w:r>'
            "<w:r><w:rPr><w:b/></w:rPr><w:delText>bold</w:delText></w:r>")
    record = recorded(tmp_path, w.p("A ", w.change("del", 1, runs)))
    assert "A {--old bold--}" in record.markdown
    assert [c["text"] for c in changes(record)] == ["{--old bold--}"]


def test_a_change_reads_as_the_source_has_it_across_runs_breaks_and_nesting(tmp_path):
    split = "<w:r><w:delText>Ord</w:delText></w:r><w:r><w:delText>er</w:delText><w:tab/>"\
            "<w:delText>line</w:delText></w:r>"
    body = w.p("A ", w.change("del", 1, split),
               w.change("ins", 2, '<w:r><w:t xml:space="preserve">out </w:t></w:r>',
                        w.change("del", 3, "in "), "<w:r><w:t>side</w:t></w:r>"))
    record = recorded(tmp_path, body)
    assert [c["text"] for c in changes(record)] == [
        "{--Order line--}", "{++out side++}", "{--in --}"]


def test_sections_and_row_ids_are_those_of_the_accepted_document(tmp_path):
    body = "".join([
        w.p("List of ", w.change("ins", 1, "Good "), "Widgets", w.change("del", 2, " Old"),
            style="Heading1"),
        w.p(w.change("del", 3, "Retired heading"), style="Heading1"),
        w.table([["Name", w.p("Top", w.change("ins", 4, "ic"))],
                 [w.p(w.change("del", 5, "Cog")), w.p(w.change("del", 6, "WID_COG_Q"))],
                 ["Gear", w.p("WID_", w.change("del", 7, "OLD"), w.change("ins", 8, "NEW"),
                              "_Q")]]),
    ])
    record = recorded(tmp_path, body)
    assert [(s["id"], s["title"]) for s in record.sections] == [
        ("list-of-good-widgets", "List of Good Widgets")]
    assert "## List of {++Good ++}Widgets{-- Old--} {#list-of-good-widgets}" in record.markdown
    assert "{--Retired heading--}" in record.markdown
    assert "# {--Retired" not in record.markdown
    assert record.tables[0]["columns"] == ["Name", "Topic"]
    assert [r["id"] for r in record.rows] == [f"{BASE}#t1.r1", f"{BASE}#t1.r2"]
    assert record.rows[0]["cells"] == ["{--Cog--}", "{--WID_COG_Q--}"]
    assert record.rows[1]["fields"] == {"Name": "Gear", "Topic": "WID_{--OLD--}{++NEW++}_Q"}
    (cog,) = changes(record, text="{--Cog--}")
    assert (cog["section"], cog["row"]) == ("list-of-good-widgets", f"{BASE}#t1.r1")
    assert record.checked["sections"] == [1, 1]
    assert record.checked["table rows"] == [3, 3]
    assert gaps(record) == []


def test_a_deleted_heading_is_sent_without_its_heading_style(tmp_path):
    marked = mark(data(tmp_path, w.p(w.change("del", 1, "Gone"), style="Heading1")
                       + w.p(w.change("ins", 2, "New"), style="Heading1")))
    headings = probe(marked.data, "docx").headings
    assert [marked.tracked.marked(h.title) for h in headings] == ["{++New++}"]


def listed(*content, gone=None):
    """An item of list 3. `gone` is the change that removed its paragraph mark."""
    removed = f'<w:rPr><w:{gone} w:id="90"/></w:rPr>' if gone else ""
    number = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="3"/></w:numPr>'
    runs = "".join(c if c.startswith("<") else w.run(c) for c in content)
    return f"<w:p><w:pPr>{number}{removed}</w:pPr>{runs}</w:p>"


def numbering(data):
    """The list of each paragraph of a package. In OOXML, list "0" is no numbering."""
    namespace = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    body = ElementTree.fromstring(zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml"))
    return [p.find(f"{namespace}pPr/{namespace}numPr/{namespace}numId").get(f"{namespace}val")
            for p in body.iter(f"{namespace}p")]


def test_a_list_item_removed_with_its_paragraph_mark_takes_no_number(tmp_path):
    body = "".join([
        listed("Kept."),
        listed(w.change("del", 1, "Deleted item."), gone="del"),
        listed(w.change("moveFrom", 2, "Moved item."), gone="moveFrom"),
        listed(gone="del"),
        listed(w.change("del", 3, "Emptied item, which Word still numbers.")),
        listed("Joined to the next item.", gone="del"),
        listed(w.blip("rId1"), gone="del"),
        listed("Last."),
    ])
    marked = mark(data(tmp_path, body, media={"rId1": b.PNG}))
    assert numbering(marked.data) == ["3", "0", "0", "0", "3", "3", "3", "3"]


def test_an_empty_list_item_that_is_the_only_change_takes_no_number(tmp_path):
    marked = mark(data(tmp_path, listed("One.") + listed(gone="del") + listed("Two.")))
    assert numbering(marked.data) == ["3", "0", "3"]


@pytest.mark.parametrize("words", ["Words.", w.change("ins", 1, "Words.")])
def test_a_deleted_picture_is_not_sent_to_the_reader_as_a_figure(tmp_path, words):
    gone = w.change("del", 2, w.blip("rId1"))
    source = data(tmp_path, w.p(words, gone) + w.p(w.blip("rId2")),
                  media={"rId1": b.PNG + b"a", "rId2": b.PNG + b"b"})
    sent = probe(mark(source).data, "docx")
    assert [f.media for f in sent.figures] == ["word/media/rId2.png"]
    assert [f.deleted for f in probe(source, "docx").figures] == [True, False]


def test_moved_text_is_recovered_at_both_ends(tmp_path):
    body = "".join([
        w.p("Start."),
        w.moved("From", "move1", 10, w.p(w.change("moveFrom", 11, "The travelling paragraph."))),
        w.p("Middle."),
        w.moved("To", "move1", 12, w.p(w.change("moveTo", 13, "The travelling paragraph."))),
    ])
    before = build(read(data(tmp_path, body)), BASE, "docx", probe(data(tmp_path, body), "docx"))
    assert [g["text"] for g in gaps(before)] == ["The travelling paragraph."]
    record = recorded(tmp_path, body)
    assert gaps(record) == []
    assert ("Start.\n\n{--The travelling paragraph.--}\n\nMiddle.\n\n"
            "{++The travelling paragraph.++}") in record.markdown
    assert [(c["change"], c["move"]) for c in changes(record)] == [
        ("moved from", "move1"), ("moved to", "move1")]
    assert record.checked["paragraphs"] == [3, 3]


def test_deleted_text_is_nowhere_in_a_record_outside_its_marks(tmp_path):
    body = "".join([
        w.p("Introduction", style="Heading1"),
        w.p(w.change("del", 1, "SECRETLY gone paragraph")),
        w.p(w.change("del", 2, "SECRETLY gone heading"), style="Heading1"),
        w.p("Stays ", w.change("ins", 3, "added ", w.change("del", 4, "SECRETLY nested"),
                               '<w:r><w:t>still</w:t></w:r>')),
        w.table([["Name"], [w.p(w.change("del", 5, "SECRETLY cell"))]]),
        w.p("Tab", w.change("del", 6, "<w:r><w:delText>SECRETLY one</w:delText><w:br/>"
                                      "<w:delText>SECRETLY two</w:delText></w:r>")),
    ])
    record = recorded(tmp_path, body, footer=w.p("Footer ", w.change("del", 7, "SECRETLY foot")))
    assert "SECRETLY" not in plain(record)
    assert everything(record).count("SECRETLY") >= 7
    assert not _RESERVED.search(everything(record))
    assert "{++added ++}{--SECRETLY nested--}{++still++}" in record.markdown
    assert "{--SECRETLY one SECRETLY two--}" in record.markdown
    (foot,) = [c for c in changes(record) if c["state"] == "left out"]
    assert foot["actor"] == "code" and "footer" in foot["reason"]
    assert foot["text"] == "{--SECRETLY foot--}"
    assert [c["change"] for c in changes(record, state="recorded")] == [
        "deleted", "deleted", "inserted", "deleted", "deleted", "deleted"]


def test_a_deleted_footnote_is_not_shown_as_a_note_nothing_refers_to(tmp_path):
    body = w.p("Words", w.change("del", 1, w.ref("footnote", 1)))
    record = recorded(tmp_path, body, footnotes=w.note("footnote", 1, "SECRETLY noted"))
    assert "SECRETLY" not in plain(record)
    (lost,) = changes(record)
    assert (lost["state"], lost["text"]) == ("gap", "{--SECRETLY noted--}")


def test_text_of_a_deleted_text_box_and_a_deleted_equation_stays_marked(tmp_path):
    box = ("<w:r><w:pict><v:shape><v:textbox><w:txbxContent><w:p><w:r><w:t>SECRETLY boxed</w:t>"
           "</w:r></w:p></w:txbxContent></v:textbox></v:shape></w:pict></w:r>")
    equation = ('<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
                "<m:r><m:t>SECRETLY=2</m:t></m:r></m:oMath>")
    record = recorded(tmp_path, w.p("A", w.change("del", 1, box))
                      + w.p("B", w.change("del", 2, equation)))
    assert "A{--SECRETLY boxed--}" in record.markdown
    assert "SECRETLY" not in plain(record)
    (math,) = changes(record, state="gap")
    assert "equation" in math["reason"] and math["text"] == "{--SECRETLY=2--}"


def test_the_copy_of_a_change_for_old_readers_is_not_a_second_change(tmp_path):
    def box(first):
        # Word writes the copy under change ids of its own.
        changed = w.change("ins", first, "new") + w.change("del", first + 1, "old")
        return f"<w:r><w:txbxContent>{w.p(changed)}</w:txbxContent></w:r>"

    both = ('<w:r><mc:AlternateContent><mc:Choice Requires="wps"><w:drawing>' + box(1)
            + "</w:drawing></mc:Choice><mc:Fallback><w:pict>" + box(3)
            + "</w:pict></mc:Fallback></mc:AlternateContent></w:r>")
    record = recorded(tmp_path, w.p("Words."), footer=w.p(both))
    assert [(c["change"], c["state"]) for c in changes(record)] == [
        ("inserted", "left out"), ("deleted", "left out")]


def test_a_deleted_equation_run_with_several_texts_is_read(tmp_path):
    equation = ('<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math">'
                "<m:r><m:t>SECRETLY=</m:t><m:t>2</m:t></m:r></m:oMath>")
    record = recorded(tmp_path, w.p("B", w.change("del", 1, equation)))
    assert [c["text"] for c in changes(record)] == ["{--SECRETLY=2--}"]
    assert "SECRETLY" not in plain(record)


def test_the_tab_stops_of_a_wrapped_paragraph_are_not_text_of_its_change(tmp_path):
    stops = '<w:pPr><w:tabs><w:tab w:val="left" w:pos="720"/></w:tabs></w:pPr>'
    record = recorded(tmp_path, w.p(w.change("ins", 1, f"<w:p>{stops}{w.run('Wrapped.')}</w:p>")))
    assert [c["text"] for c in changes(record)] == ["{++Wrapped.++}"]


_SYMBOL = '<w:r><w:sym w:font="Wingdings" w:char="F0FC"/></w:r>'


def test_a_symbol_or_hyphen_of_a_change_is_between_its_marks(tmp_path):
    approved = ('<w:r><w:delText xml:space="preserve">Approved </w:delText>'
                '<w:sym w:font="Wingdings" w:char="F0FC"/></w:r>')
    box = f"<w:r><w:pict><v:shape><v:textbox><w:txbxContent><w:p>{_SYMBOL}</w:p>" \
          "</w:txbxContent></v:textbox></v:shape></w:pict></w:r>"
    body = "".join([
        w.p("A ", w.change("del", 1, approved)),
        w.p("B ", w.change("del", 2, _SYMBOL)),
        w.p("C ", w.change("ins", 3, _SYMBOL)),
        w.p("e", w.change("ins", 4, "<w:r><w:noBreakHyphen/></w:r>"), "mail"),
        w.p("D ", w.change("del", 5, box)),
    ])
    record = recorded(tmp_path, body)
    assert [(c["text"], c["state"]) for c in changes(record)] == [
        (f"{{--Approved {SYMBOL}--}}", "recorded"), (f"{{--{SYMBOL}--}}", "recorded"),
        (f"{{++{SYMBOL}++}}", "recorded"), ("{++-++}", "recorded"),
        (f"{{--{SYMBOL}--}}", "recorded")]
    for shown in (f"A {{--Approved {SYMBOL}--}}", f"B {{--{SYMBOL}--}}", f"C {{++{SYMBOL}++}}",
                  "e{++-++}mail", f"D {{--{SYMBOL}--}}"):
        assert shown in record.markdown
    assert SYMBOL not in plain(record).replace(f"{{++{SYMBOL}++}}", "")
    assert gaps(record) == []


def test_a_symbol_of_a_deleted_footnote_is_part_of_its_deletion(tmp_path):
    note = f'<w:footnote w:id="1"><w:p>{w.run("Noted ")}{_SYMBOL}</w:p></w:footnote>'
    record = recorded(tmp_path, w.p("Words", w.change("del", 1, w.ref("footnote", 1))),
                      footnotes=note)
    assert [c["text"] for c in changes(record)] == [f"{{--Noted {SYMBOL}--}}"]


def test_a_symbol_the_reader_did_not_return_is_a_gap(tmp_path):
    def damage(document):
        document["texts"][1]["text"] = ""

    record = recorded(tmp_path, w.p("One.") + w.p(w.change("del", 1, _SYMBOL)), damage)
    (lost,) = changes(record)
    assert (lost["state"], lost["text"]) == ("gap", f"{{--{SYMBOL}--}}")


def test_marks_inside_deleted_text_cannot_close_the_span(tmp_path):
    record = recorded(tmp_path, w.p("A", w.change("del", 1, "x --} SECRETLY")))
    assert "A{--x --\\} SECRETLY--}" in record.markdown


def test_a_change_the_reader_did_not_return_is_a_gap(tmp_path):
    def damage(document):
        document["texts"][1]["text"] = ""

    record = recorded(tmp_path, w.p("One.") + w.p(w.change("del", 1, "SECRETLY dropped")), damage)
    (lost,) = changes(record)
    assert (lost["state"], lost["text"]) == ("gap", "{--SECRETLY dropped--}")
    assert "not in what the reader returned" in lost["reason"]


def test_deleted_text_that_the_reader_returns_without_marks_fails_the_record(tmp_path):
    def damage(document):
        document["texts"][1]["text"] = _RESERVED.sub("", document["texts"][1]["text"])

    with pytest.raises(ValueError, match="without its mark"):
        recorded(tmp_path, w.p("One.") + w.p(w.change("del", 1, "SECRETLY bare")), damage)


def test_a_reader_that_cuts_deleted_text_apart_fails_the_record(tmp_path):
    def damage(document):
        # The middle of a text that is cut twice would carry no mark at all.
        whole = document["texts"][1]["text"]
        document["texts"][1]["text"] = whole[:5]
        document["texts"].append({**document["texts"][1], "self_ref": "#/texts/2",
                                  "text": whole[5:]})
        document["body"]["children"].append({"$ref": "#/texts/2"})

    with pytest.raises(ValueError, match="cut deleted text apart"):
        recorded(tmp_path, w.p("One.") + w.p(w.change("del", 1, "SECRETLY halved")), damage)


def test_a_change_of_blank_text_is_not_a_span(tmp_path):
    record = recorded(tmp_path, w.p("A", w.change("ins", 1, " "), "B",
                                    w.change("del", 2, "  "), "C"))
    assert "A BC" in record.markdown
    assert changes(record) == [] and "{" not in record.markdown


def test_a_source_that_holds_a_mark_character_is_refused(tmp_path):
    with pytest.raises(ProbeError, match="reserved"):
        mark(data(tmp_path, w.p("odd \U00100000", w.change("ins", 1, "x"))))


def test_the_tools_count_the_changes_of_each_document(tmp_path):
    body = "".join([
        w.p("Introduction", style="Heading1"),
        w.p("A ", w.change("ins", 1, "one "), w.change("ins", 2, "two "),
            w.change("del", 3, "SECRETLY three")),
        w.moved("From", "m", 4, w.p(w.change("moveFrom", 5, "Wandering line."))),
        w.moved("To", "m", 6, w.p(w.change("moveTo", 7, "Wandering line."))),
    ])
    folder = tmp_path / "in"
    w.docx(folder / "Widget Design v1.0.docx", body)
    store = JobStore(tmp_path / "jobs")
    job = scan_folder(folder, store)["job"]
    counted = {"inserted": 2, "deleted": 1, "moved from": 1, "moved to": 1}
    with serving(FakeServe(read, pending_polls=0)) as fake:
        summary = extract_documents(
            store, job, DoclingReader(DoclingServe(fake.url), LocalDocling(version=lambda: None)),
            namespace="acme")
    assert summary["tracked_changes"] == counted
    (row,) = summary["documents"]["listed"]
    assert row["tracked_changes"] == counted and row["gaps"] == 0
    assert coverage(store, job)["documents"]["tracked_changes"] == counted
    page = list_elements(store, job, row["document"], state="recorded", limit=100)
    assert sum(e["kind"] == "tracked change" for e in page["elements"]) == 5
    out = store.directory / job / row["directory"]
    header = yaml.safe_load((out / "record.yaml").read_text(encoding="utf-8"))
    assert header["tracked_changes"] == counted
    for file in out.iterdir():
        written = file.read_text(encoding="utf-8")
        assert "SECRETLY" not in _DELETIONS.sub("", written), file.name
        assert not _RESERVED.search(written), file.name
    assert "{--SECRETLY three--}" in (out / "docling.json").read_text(encoding="utf-8")
