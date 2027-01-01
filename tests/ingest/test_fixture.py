"""Records built from what Docling 2.156.0 itself returned for the files in `fixtures/`.

All files are synthetic. `widgets.docling.json` is the `DoclingDocument` of a local
docling-serve 1.41.0 for `widgets.docx`. `tracked.docling.json` is what Docling returned for the
copy of `tracked.docx` that `mark` makes of it. `fixtures/lists/README.md` describes the numbered
lists and the releases that read them.
"""
import io
import json
import zipfile
from pathlib import Path
from xml.etree import ElementTree

import pytest

from hive.ingest.document.probe import probe
from hive.ingest.document.record import build
from hive.ingest.document.tracked import counts, mark

FIXTURES = Path(__file__).parent / "fixtures"


def test_real_docling_output_matches_its_source_with_no_gap():
    document = json.loads((FIXTURES / "widgets.docling.json").read_text(encoding="utf-8"))
    record = build(document, "acme/doc/widgets@v1", "docx",
                   probe((FIXTURES / "widgets.docx").read_bytes(), "docx"))
    assert record.checked == {"sections": [4, 4], "table rows": [3, 3], "paragraphs": [17, 17],
                              "footnotes and endnotes": [0, 0], "figures": [1, 1]}
    assert [s["id"] for s in record.sections] == [
        "introduction", "purpose", "list-of-widgets", "list-of-widgets.purpose"]
    assert [r["cells"] for r in record.rows] == [
        ["Gear", "WID_ORD_GEAR_Q", "SaveGear"], ["Cog", "WID_ORD_COG_Q", "Save|Cog"]]
    assert [(f["id"], f["section"]) for f in record.figures] == [("fig01", "list-of-widgets")]
    left_out = [(e["kind"], e.get("text")) for e in record.elements if e["state"] == "left out"]
    assert left_out == [("picture", None), ("text", "ACME confidential"),
                        ("text", "Last changed: 01/02/2030")]
    assert [e["kind"] for e in record.elements if e["state"] == "gap"] == ["figure"]
    assert "Send to WID_GET_TOPIC now." in record.markdown


def test_real_docling_output_carries_every_tracked_change_where_it_is():
    document = json.loads((FIXTURES / "tracked.docling.json").read_text(encoding="utf-8"))
    source = (FIXTURES / "tracked.docx").read_bytes()
    record = build(document, "acme/doc/flow@v1", "docx", probe(source, "docx"), (),
                   mark(source).tracked)
    assert record.checked == {"sections": [3, 3], "table rows": [4, 4], "paragraphs": [18, 18],
                              "footnotes and endnotes": [0, 0], "figures": [0, 0]}
    # The deleted heading opens no section and takes no heading number.
    assert [(s["id"], s["number"]) for s in record.sections] == [
        ("widget-intake-flow", "1"), ("topics", "2"), ("moves", "3")]
    assert [r["id"].partition("#")[2] for r in record.rows] == ["t1.r1", "t1.r2", "t1.r3"]
    assert record.rows[0]["cells"] == ["Gear", "WID_ORD_{--OLD--}{++NEW++}_Q"]
    for shown in ("## 1 Widget {++Intake ++}Flow {#widget-intake-flow}",
                  "The service {--used to poll --}{++now receives ++}each order.",
                  "{--Retired Batch Window--}",
                  "{--This paragraph travels to the end of the file.--}",
                  "{++This paragraph travels to the end of the file.++}",
                  "Stays in the middle {--with a broken line--}.",
                  "Box {--Boxed removed note--}gone.",
                  "Link see {++the guide++}{--the memo--}",
                  "{++Outer words ++}{--inner removed --}{++kept++}"):
        assert shown in record.markdown
    assert counts(record.elements) == {"inserted": 7, "deleted": 11, "moved from": 1,
                                       "moved to": 1}
    changes = [e for e in record.elements if e["kind"] == "tracked change"]
    assert {(e["author"], e["date"]) for e in changes} == {("Ada Example", "2030-01-02T03:04:05Z")}
    assert [e["text"] for e in changes if e["state"] == "left out"] == ["{++2030++}", "{--2029--}"]
    # Only the equation cannot carry a mark.
    (equation,) = [e for e in record.elements if e["state"] == "gap"]
    assert equation["text"] == "{--r=oldrate--}"
    assert "oldrate" not in record.markdown


def _body(data: bytes) -> str:
    part = zipfile.ZipFile(io.BytesIO(data)).read("word/document.xml")
    return ElementTree.canonicalize(part.decode("utf-8"))


_ONE_REMOVED = ["1. Kept one.", "{--Removed item.--}", "2. Last one."]


@pytest.mark.parametrize("case, lines", [
    ("deleted-item", _ONE_REMOVED),
    ("deleted-item-with-pPrChange", _ONE_REMOVED),
    # A known limit: Word joins "Alpha" and "Beta." into item 2, and numbers the last item 3.
    ("joined-item", ["1. Kept one.", "2. Alpha", "3. Beta.", "4. Last one."]),
])
def test_real_docling_output_numbers_the_list_around_a_removed_paragraph_mark(case, lines):
    lists = FIXTURES / "lists"
    source = (lists / f"{case}.docx").read_bytes()
    marked = mark(source)
    # The recorded output stands for the reader only while it is sent the copy that was recorded.
    assert _body(marked.data) == _body((lists / f"{case}.marked.docx").read_bytes())
    document = json.loads((lists / f"{case}.docling.json").read_text(encoding="utf-8"))
    record = build(document, "acme/doc/list@v1", "docx", probe(source, "docx"), (),
                   marked.tracked)
    assert [line for line in record.markdown.splitlines() if line] == lines
    assert [e for e in record.elements if e["state"] == "gap"] == []
