"""The native reader of spreadsheets: every cell as the file stores it, and nothing in silence."""
import hashlib

import pytest

from hive.ingest.sheets.read import SheetError, read_delimited, read_xlsx
from tests.ingest import builders as b
from tests.ingest import xlsxbuild as x

LONG = "Rule line one\nand line two \xa0 with spaces  " + "x" * 40_000


def only(book):
    (sheet,) = book.sheets
    return sheet


def extras(book, kind):
    return [e for e in book.extras if e.kind == kind]


def test_strings_are_kept_as_the_file_stores_them():
    body = x.worksheet(x.data([
        [x.cell("A1", 0, kind="s"), LONG, "  padded  ", x.cell("D1", 1, kind="s")],
    ]))
    shared = ["Field", ("<si><r><t>Rich </t></r><r><t>text</t></r>"
                        '<rPh sb="0" eb="1"><t>phonetic</t></rPh></si>')]
    sheet = only(read_xlsx(x.package({"S": body}, shared=shared)))
    assert sheet.name == "S"
    assert sheet.cells == {1: {1: "Field", 2: LONG, 3: "  padded  ", 4: "Rich text"}}


def test_the_escapes_of_a_string_are_read():
    body = x.worksheet(x.data([["a_x000D_b", "_x005F_x000D_", "_xD83D__xDE00_", "_xZZZZ_"]]))
    sheet = only(read_xlsx(x.package({"S": body})))
    assert sheet.cells[1] == {1: "a\rb", 2: "_x000D_", 3: "\U0001F600", 4: "_xZZZZ_"}


def test_numbers_booleans_and_errors_are_kept():
    body = x.worksheet(x.data([[
        50, True, False, x.cell("D1", "#REF!", kind="e"),
        x.cell("E1", "0.10000000000000001", kind="n"),
        x.cell("F1", "12345678901234567890", kind="n"),
        x.cell("G1", "1.5E+3", kind="n"),
        x.cell("H1", 42, style=x.ZEROS),
        x.cell("I1", 0.25, style=x.PERCENT),
    ]]))
    sheet = only(read_xlsx(x.package({"S": body})))
    assert sheet.cells[1] == {1: "50", 2: "TRUE", 3: "FALSE", 4: "#REF!", 5: "0.1",
                              6: "12345678901234567890", 7: "1500", 8: "42", 9: "0.25"}
    # A format that changes what a person sees is kept beside the value.
    assert sheet.formats == {(1, 8): "00000", (1, 9): "0%"}


def test_dates_read_as_dates_and_keep_the_stored_number():
    body = x.worksheet(x.data([[
        x.cell("A1", 45292, style=x.DATE), x.cell("B1", 45292.5, style=x.DATETIME),
        x.cell("C1", 0.75, style=x.TIME), x.cell("D1", 1.5, style=x.DURATION),
        x.cell("E1", "2024-03-01T00:00:00", kind="d"),
    ]]))
    sheet = only(read_xlsx(x.package({"S": body})))
    assert sheet.cells[1] == {1: "2024-01-01", 2: "2024-01-01T12:00:00", 3: "18:00:00",
                              4: "36:00:00", 5: "2024-03-01T00:00:00"}
    assert sheet.raw[(1, 1)] == "45292" and sheet.raw[(1, 4)] == "1.5"


def test_the_1904_date_system_is_read():
    body = x.worksheet(x.data([[x.cell("A1", 0 + 1, style=x.DATE)]]))
    book = x.package({"S": body}, properties='<workbookPr date1904="1"/>')
    assert only(read_xlsx(book)).cells[1] == {1: "1904-01-02"}


def test_a_formula_keeps_its_stored_result_and_its_text():
    body = x.worksheet(
        "<sheetData><row r=\"1\">"
        + x.cell("A1", 3, formula="1+2")
        + x.cell("B1", "ab", formula='"a"&"b"')
        + '<c r="C1"><f t="shared" ref="C1:C2" si="0">A1*2</f><v>6</v></c>'
        + "</row><row r=\"2\"><c r=\"C2\"><f t=\"shared\" si=\"0\"/><v>0</v></c>"
        + x.cell("D2", formula="NOW()")
        + "</row></sheetData>")
    book = read_xlsx(x.package({"S": body}))
    sheet = only(book)
    assert sheet.cells == {1: {1: "3", 2: "ab", 3: "6"}, 2: {3: "0"}}
    assert sheet.formulas == {(1, 1): "=1+2", (1, 2): '="a"&"b"', (1, 3): "=A1*2",
                              (2, 3): "=A2*2", (2, 4): "=NOW()"}
    # A formula with no stored result has no value to record, and that is a gap.
    (gap,) = extras(book, "formula")
    assert (gap.state, gap.sheet, gap.ref) == ("gap", 0, "D2")


def test_rows_and_cells_without_references_are_counted_in_order():
    body = x.worksheet('<sheetData><row><c t="inlineStr"><is><t>a</t></is></c>'
                       '<c t="inlineStr"><is><t>b</t></is></c></row>'
                       '<row r="5"><c r="C5"><v>1</v></c><c><v>2</v></c></row>'
                       "<row><c><v>3</v></c></row></sheetData>")
    assert only(read_xlsx(x.package({"S": body}))).cells == {
        1: {1: "a", 2: "b"}, 5: {3: "1", 4: "2"}, 6: {1: "3"}}


def test_empty_cells_are_not_cells_and_a_cell_of_spaces_is_one():
    body = x.worksheet(x.data([["", "   ", x.cell("C1", style=x.ZEROS), "x"]]))
    assert only(read_xlsx(x.package({"S": body}))).cells == {1: {2: "   ", 4: "x"}}


def test_a_wrong_dimension_cuts_nothing_off():
    body = x.worksheet(x.data([["a", "b"], ["c", "d"]]), before='<dimension ref="A1"/>')
    assert only(read_xlsx(x.package({"S": body}))).cells == {1: {1: "a", 2: "b"},
                                                             2: {1: "c", 2: "d"}}


def test_sheets_keep_their_order_and_state():
    sheets = {"One": x.worksheet(x.data([["a"]])), "Two": x.worksheet(x.data([["b"]]))}
    book = read_xlsx(x.package(sheets, states={"Two": "hidden"}))
    assert [(s.name, s.state) for s in book.sheets] == [("One", "visible"), ("Two", "hidden")]


def test_merged_ranges_and_hidden_rows_and_columns_are_read():
    body = x.worksheet(
        x.data([["a", "b"], ["c"]], hidden=[2])
        + '<mergeCells count="1"><mergeCell ref="A1:A2"/></mergeCells>',
        before='<cols><col min="2" max="3" hidden="1" width="0"/></cols>')
    sheet = only(read_xlsx(x.package({"S": body})))
    assert sheet.merges == [(1, 1, 2, 1)]
    assert sheet.hidden_rows == {2}
    assert sheet.hidden_columns == [(2, 3)]


_THREADED = "http://schemas.microsoft.com/office/2017/10/relationships/threadedComment"


def test_comments_are_read_and_a_threaded_comment_replaces_its_old_copy():
    legacy = (f'<comments xmlns="{x.MAIN}"><authors><author>Ann</author></authors><commentList>'
              '<comment ref="A1" authorId="0"><text><r><t>Check </t></r><r><t>this</t></r></text>'
              '</comment><comment ref="B1" authorId="0"><text><t>[Threaded comment] copy</t></text>'
              "</comment></commentList></comments>")
    threaded = ('<ThreadedComments xmlns="http://schemas.microsoft.com/office/spreadsheetml/'
                '2018/threadedcomments">'
                '<threadedComment ref="B1" personId="{P1}" id="{1}"><text>Why two?</text>'
                '</threadedComment><threadedComment ref="B1" personId="{P1}" id="{2}" '
                'parentId="{1}"><text>One is spare.</text></threadedComment></ThreadedComments>')
    persons = ('<personList xmlns="http://schemas.microsoft.com/office/spreadsheetml/2018/'
               'threadedcomments"><person displayName="Bo" id="{P1}"/></personList>')
    book = read_xlsx(x.package(
        {"S": x.worksheet(x.data([["a", "b"]]))},
        parts={
            "xl/comments1.xml": legacy, "xl/threadedComments/threadedComment1.xml": threaded,
            "xl/persons/person.xml": persons,
            "xl/worksheets/_rels/sheet1.xml.rels": x.rels({
                "rId1": ("comments", "../comments1.xml"),
                "rId2": (_THREADED, "../threadedComments/threadedComment1.xml")}),
        }))
    assert [(c.row, c.column, c.author, c.text) for c in only(book).comments] == [
        (1, 1, "Ann", "Check this"), (1, 2, "Bo", "Why two?"), (1, 2, "Bo", "One is spare.")]
    (copy,) = extras(book, "comment copy")
    assert (copy.state, copy.ref) == ("left out", "B1")


def test_hyperlinks_are_read():
    body = x.worksheet(
        x.data([["a", "b"]])
        + '<hyperlinks><hyperlink ref="A1" r:id="rId1"/>'
          '<hyperlink ref="B1" location="\'Other\'!A1"/></hyperlinks>')
    book = read_xlsx(x.package({"S": body}, parts={
        "xl/worksheets/_rels/sheet1.xml.rels": x.rels(
            {"rId1": ("hyperlink", "https://widgets.invalid/spec#part")}, external=["rId1"])}))
    assert only(book).links == {(1, 1): "https://widgets.invalid/spec#part",
                                (1, 2): "#'Other'!A1"}


_XDR = "http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"
PNG = b.PNG


def drawing(*objects: str) -> str:
    anchors = "".join(
        f"<xdr:twoCellAnchor><xdr:from><xdr:col>1</xdr:col><xdr:row>{n}</xdr:row></xdr:from>"
        f"<xdr:to><xdr:col>2</xdr:col><xdr:row>{n + 1}</xdr:row></xdr:to>{held}"
        "</xdr:twoCellAnchor>" for n, held in enumerate(objects, 1))
    return f'<xdr:wsDr xmlns:xdr="{_XDR}" xmlns:a="{_A}" xmlns:r="{x.R}">{anchors}</xdr:wsDr>'


SHAPE = ("<xdr:sp><xdr:txBody><a:p><a:r><a:t>Send the </a:t></a:r><a:r><a:t>order</a:t></a:r>"
         "</a:p><a:p><a:r><a:t>then wait</a:t></a:r></a:p></xdr:txBody></xdr:sp>")
BARE = "<xdr:cxnSp/>"
PICTURE = '<xdr:pic><xdr:blipFill><a:blip r:embed="rId1"/></xdr:blipFill></xdr:pic>'
CHART = ('<xdr:graphicFrame><a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/'
         'drawingml/2006/chart"/></a:graphic></xdr:graphicFrame>')


def drawn(*objects: str, **parts) -> bytes:
    return x.package(
        {"S": x.worksheet(x.data([["a"]]) + '<drawing r:id="rId1"/>')},
        parts={
            "xl/worksheets/_rels/sheet1.xml.rels": x.rels(
                {"rId1": ("drawing", "../drawings/drawing1.xml")}),
            "xl/drawings/drawing1.xml": drawing(*objects),
            "xl/drawings/_rels/drawing1.xml.rels": x.rels(
                {"rId1": ("image", "../media/image1.png")}),
            "xl/media/image1.png": PNG, **parts,
        })


def test_the_text_of_a_shape_is_recorded_and_what_cannot_be_read_is_a_gap():
    book = read_xlsx(drawn(SHAPE, BARE, PICTURE, CHART))
    (text,) = extras(book, "shape text")
    assert (text.state, text.sheet, text.ref, text.text) == (
        "recorded", 0, "B2", "Send the order\nthen wait")
    (bare,) = extras(book, "shape")
    assert (bare.state, bare.ref) == ("gap", "B3")
    (picture,) = extras(book, "picture")
    assert (picture.state, picture.ref) == ("gap", "B4")
    assert picture.sha256 == hashlib.sha256(PNG).hexdigest()
    (chart,) = extras(book, "chart")
    assert (chart.state, chart.ref) == ("gap", "B5")


def test_a_shape_that_a_file_writes_twice_for_old_readers_is_read_once():
    twice = (f'<mc:AlternateContent xmlns:mc="{_MC}"><mc:Choice Requires="a14">{SHAPE}'
             f"</mc:Choice><mc:Fallback>{SHAPE}</mc:Fallback></mc:AlternateContent>")
    assert len(extras(read_xlsx(drawn(twice)), "shape text")) == 1


def test_a_picture_that_no_read_part_places_is_still_listed():
    book = read_xlsx(x.package({"S": x.worksheet(x.data([["a"]]))},
                               parts={"xl/media/image9.png": PNG}))
    (picture,) = extras(book, "picture")
    assert (picture.state, picture.sheet) == ("gap", None)
    assert "xl/media/image9.png" in picture.reason


def test_page_headers_and_footers_are_left_out_with_their_text():
    body = x.worksheet(x.data([["a"]]) + "<headerFooter><oddHeader>&amp;LInternal widgets"
                       "</oddHeader><oddFooter>&amp;RPage &amp;P</oddFooter></headerFooter>")
    book = read_xlsx(x.package({"S": body}))
    assert [(e.kind, e.state, e.text) for e in book.extras] == [
        ("page header", "left out", "&LInternal widgets"),
        ("page footer", "left out", "&RPage &P")]


def test_data_validation_lists_are_recorded():
    body = x.worksheet(
        x.data([["a"]])
        + '<dataValidations count="1"><dataValidation type="list" sqref="B2:B9" '
          'promptTitle="Pick" prompt="One colour"><formula1>"red,green"</formula1>'
          "</dataValidation></dataValidations>"
        + '<extLst><ext xmlns:x14="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main">'
          '<x14:dataValidations xmlns:xm="http://schemas.microsoft.com/office/excel/2006/main">'
          '<x14:dataValidation type="list"><x14:formula1><xm:f>Lists!$A$1:$A$3</xm:f>'
          "</x14:formula1><xm:sqref>C2</xm:sqref></x14:dataValidation></x14:dataValidations>"
          "</ext></extLst>")
    found = extras(read_xlsx(x.package({"S": body})), "data validation")
    assert [(e.state, e.ref, e.text) for e in found] == [
        ("recorded", "B2:B9", 'list: "red,green"\nPick\nOne colour'),
        ("recorded", "C2", "list: Lists!$A$1:$A$3")]


def test_defined_names_are_recorded_but_not_the_print_areas_of_excel():
    book = read_xlsx(x.package(
        {"S": x.worksheet(x.data([["a"]]))},
        workbook='<definedNames><definedName name="_xlnm.Print_Area">S!A1</definedName>'
                 '<definedName name="Colours">S!$A$1</definedName></definedNames>'))
    assert [(e.kind, e.state, e.text) for e in book.extras] == [
        ("defined name", "recorded", "Colours = S!$A$1")]


@pytest.mark.parametrize(("part", "kind", "state"), [
    ("xl/vbaProject.bin", "macros", "gap"),
    ("xl/embeddings/oleObject1.bin", "embedded object", "gap"),
    ("xl/connections.xml", "data connection", "left out"),
    ("xl/externalLinks/externalLink1.xml", "external link", "left out"),
    ("xl/pivotCache/pivotCacheRecords1.xml", "pivot cache", "left out"),
    ("xl/revisions/revisionLog1.xml", "revision history", "left out"),
    ("xl/novel/thing1.xml", "unknown part", "gap"),
])
def test_every_part_that_holds_content_is_listed(part, kind, state):
    book = read_xlsx(x.package({"S": x.worksheet(x.data([["a"]]))}, parts={part: "<x/>"}))
    ((found),) = book.extras
    assert (found.kind, found.state) == (kind, state)
    assert part in found.reason


def test_the_parts_that_hold_no_content_are_not_listed():
    parts = {name: "<x/>" for name in (
        "docProps/core.xml", "docProps/app.xml", "docProps/custom.xml", "customXml/item1.xml",
        "xl/theme/theme1.xml", "xl/calcChain.xml", "xl/printerSettings/printerSettings1.bin",
        "xl/customProperty1.bin", "xl/tables/table1.xml", "xl/pivotTables/pivotTable1.xml",
        "xl/pivotCache/pivotCacheDefinition1.xml", "xl/metadata.xml",
        "xl/namedSheetViews/namedSheetView1.xml", "[trash]/0000.dat", "xl/slicers/slicer1.xml",
        "xl/slicerCaches/slicerCache1.xml", "docMetadata/LabelInfo.xml")}
    assert read_xlsx(x.package({"S": x.worksheet(x.data([["a"]]))}, parts=parts)).extras == []


def test_a_chart_sheet_is_a_gap():
    book = x.package({"S": x.worksheet(x.data([["a"]]))}, parts={
        "xl/chartsheets/sheet1.xml": "<chartsheet/>",
        "xl/workbook.xml": (
            f'<workbook xmlns="{x.MAIN}" xmlns:r="{x.R}"><sheets>'
            '<sheet name="S" sheetId="1" r:id="rId1"/><sheet name="Graph" sheetId="2" r:id="rId9"/>'
            "</sheets></workbook>"),
        "xl/_rels/workbook.xml.rels": x.rels({
            "rId1": ("worksheet", "worksheets/sheet1.xml"),
            "rId9": ("chartsheet", "chartsheets/sheet1.xml")}),
    })
    read = read_xlsx(book)
    assert [s.name for s in read.sheets] == ["S"]
    (gap,) = read.extras
    assert (gap.kind, gap.state, gap.text) == ("chart sheet", "gap", "Graph")


@pytest.mark.parametrize("data", [
    b"not a package",
    x.package({"S": '<!DOCTYPE a [<!ENTITY b "c">]><worksheet/>'}),
    x.package({"S": "<worksheet><sheetData><row>"}),
    x.package({"S": x.worksheet(x.data([[x.cell("A1", 99, kind="s")]]))}, shared=["a"]),
])
def test_a_workbook_that_cannot_be_read_whole_is_refused(data):
    with pytest.raises(SheetError):
        read_xlsx(data)


def test_a_csv_file_is_read_with_its_own_delimiter_and_every_line_break():
    data = b'Name;Rule;Note\r\nwidget;"copy; then ""trim""";"two\nlines"\r\n;;\r\n'
    sheet = only(read_delimited(data))
    assert sheet.cells == {1: {1: "Name", 2: "Rule", 3: "Note"},
                           2: {1: "widget", 2: 'copy; then "trim"', 3: "two\nlines"}}


@pytest.mark.parametrize(("data", "second"), [
    (b"a,b,c\n1,2,3\n", "b"),
    (b"a\tb\tc\n1\t2\t3\n", "b"),
    (b"a|b|c\n1|2|3\n", "b"),
    ("a,b\n1,2\n".encode("utf-16"), "b"),
    ("a,caf\xe9\n".encode("cp1252"), "caf\xe9"),
    (b"\xef\xbb\xbfa,b\n", "b"),
])
def test_delimiters_and_encodings(data, second):
    assert only(read_delimited(data)).cells[1][2] == second


def test_a_long_csv_field_is_never_cut():
    value = "y" * 500_000
    assert only(read_delimited(f"a,b\n1,{value}\n".encode())).cells[2][2] == value


def test_a_csv_file_with_an_open_quote_is_refused():
    with pytest.raises(SheetError):
        read_delimited(b'a,b\n1,"never closed\n')


def test_bytes_that_no_encoding_reads_are_refused():
    with pytest.raises(SheetError):
        read_delimited(b"\xff\xfea\x00b")  # UTF-16 with half a character
