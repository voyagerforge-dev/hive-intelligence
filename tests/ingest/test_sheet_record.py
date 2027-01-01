"""Mapping records and table records: rows that keep every cell and every pair, a ledger of every
element, a check against a second reader, and no secret anywhere. All content is invented."""
import io
import json
from dataclasses import replace
from xml.sax.saxutils import escape

import openpyxl
import pytest

from hive.ingest.ledger import verify_elements
from hive.ingest.sheets import check, read
from hive.ingest.sheets import record as writer
from hive.ingest.sheets.questions import Verdict
from hive.ingest.sheets.record import build
from tests.ingest import secrets as s
from tests.ingest import xlsxbuild as x

BASE = "acme/mapping/parts@v1"
LONG = "copy the id\nthen \xa0trim it  " + "z" * 40_000
HEADER = ["Field", "Type", "Description", "Required?", "Sample Values", "Customer Values",
          "JSON Mapping", "Gadget Trigger", "Note"]
# No row of these names columns in known words.
SHAPE_ONLY = [["Gadget", "Cog", "Colour"], ["g-1", "c-9", "teal"], ["g-2", "c-8", "red"]]


def merged(*ranges):
    held = "".join(f'<mergeCell ref="{r}"/>' for r in ranges)
    return f"<mergeCells>{held}</mergeCells>"


def parts_book(extra="", **more) -> bytes:
    rows = [
        ["type"],
        ["Widget Header"],
        ["Depot", "string", "Depot", "True", None, "D1", "depot"],
        HEADER,
        ["Cog list (one)"],
        ["PartId", "string", "Part id", "false", "A, B", "NA", LONG, "on create", "keep"],
        ["Colour", "string", "Colour", "false", None, "teal", "NA"],
        ["Weight", "number", "Weight", "false", None, None, None, None, "unused"],
    ]
    sheets = {"Widget Fields": x.worksheet(x.data(rows) + merged("A5:I5") + extra),
              "About": x.worksheet(x.data([["An invented schema"]]))}
    return x.package(sheets, **more)


def rows_of(record, sheet="widget-fields"):
    return {r["row"]: r for r in record.rows if r["id"].startswith(f"{record.base}#{sheet}.")}


def states(record, state):
    return [(e["kind"], e.get("reason", "")) for e in record.elements if e["state"] == state]


def everything(record) -> str:
    return json.dumps([record.rows, record.sheets, record.elements, record.checked,
                       record.counts], ensure_ascii=False)


def test_a_mapping_record_keeps_each_pair_in_one_row_with_every_cell():
    record = build(parts_book(), "xlsx", BASE, "mapping")
    rows = rows_of(record)
    assert sorted(rows) == [1, 2, 3, 4, 5, 6, 7, 8]
    assert rows[6] == {
        "id": f"{BASE}#widget-fields.r6", "sheet": "Widget Fields", "row": 6,
        "kind": "field", "section": "Cog list (one)", "field": "PartId",
        "fields": {"Field": "PartId", "Type": "string", "Description": "Part id",
                   "Required?": "false", "Sample Values": "A, B", "Customer Values": "NA",
                   "JSON Mapping": LONG, "Gadget Trigger": "on create", "Note": "keep"},
        "mapping": ["Customer Values", "JSON Mapping", "Gadget Trigger"]}
    # A row above the header that has the shape of the table is a field row too.
    assert (rows[3]["kind"], rows[3]["field"], rows[3]["section"]) == ("field", "Depot",
                                                                       "Widget Header")
    assert rows[3]["mapping"] == ["Customer Values", "JSON Mapping"]
    assert rows[4] == {
        "id": f"{BASE}#widget-fields.r4", "sheet": "Widget Fields", "row": 4,
        "kind": "header", "fields": dict(zip("ABCDEFGHI", HEADER, strict=True))}
    assert [rows[n]["kind"] for n in (1, 2, 5)] == ["section"] * 3
    assert record.counts == {"sheets": 2, "rows": 9, "cells": 39, "field_rows": 4,
                             "pairs": 7, "pairs_not_applicable": 2, "title_rows": 3,
                             "open_questions": 0}
    assert record.checked == {"sheets": [2, 2], "cells": [39, 39], "pairs": [7, 7]}
    assert states(record, "gap") == []
    verify_elements(record.elements)


def test_the_record_lists_each_sheet_with_its_header_and_counts():
    schema, about = build(parts_book(), "xlsx", BASE, "mapping").sheets
    assert (schema["id"], schema["name"], schema["state"]) == (
        "widget-fields", "Widget Fields", "visible")
    assert schema["cite"] == f"{BASE}#widget-fields"
    assert (schema["rows"], schema["cells"], schema["field_rows"], schema["pairs"]) == (8, 38, 4, 7)
    (header,) = schema["headers"]
    assert header["row"] == 4 and header["found_by"] == "names" and header["key"] == "Field"
    assert header["mapping"] == ["Customer Values", "JSON Mapping", "Gadget Trigger"]
    assert header["columns"]["G"] == "JSON Mapping"
    assert (about["headers"], about["field_rows"], about["pairs"]) == ([], 0, 0)


def test_a_value_merged_down_a_column_stands_in_each_row_of_the_range():
    rows = [["Source Field", "Target Field", "Rule"], ["a", "T", "r1"], [None, None, "r2"],
            ["b", None, "r3"]]
    book = x.package({"S": x.worksheet(x.data(rows) + merged("A2:A3", "B2:B4"))})
    record = build(book, "xlsx", BASE, "mapping")
    held = rows_of(record, "s")
    assert held[3]["fields"] == {"Source Field": "a", "Target Field": "T", "Rule": "r2"}
    assert held[3]["merged"] == {"Source Field": "A2", "Target Field": "B2"}
    assert held[4]["fields"] == {"Source Field": "b", "Target Field": "T", "Rule": "r3"}
    # Two mapping columns in three field rows.
    assert record.counts["pairs"] == 6 and record.checked["pairs"] == [6, 6]
    assert record.counts["cells"] == 9


def test_a_row_with_no_value_of_its_own_is_no_field_row():
    empty = x.cell("A5", "", formula='IF(A9="","",A9)', kind="str")
    rows = [["Field", "Type", "JSON Mapping"], ["a", "string", "x"], [None, None, "y"],
            [None, "  "], [empty], ["b", "string", "z"]]
    book = x.package({"S": x.worksheet(x.data(rows) + merged("A2:A4"))})
    record = build(book, "xlsx", BASE, "mapping")
    assert {n: r["kind"] for n, r in rows_of(record, "s").items()} == {
        1: "header", 2: "field", 3: "field", 4: "row", 5: "row", 6: "field"}
    assert (record.counts["field_rows"], record.counts["pairs"]) == (3, 3)
    assert record.checked["pairs"] == [3, 3]
    # An empty string is a stored result of a formula.
    assert not states(record, "gap")


def test_a_mapping_value_of_a_formula_that_nothing_calculated_is_a_gap():
    # openpyxl writes such a formula with an empty `<v></v>` and no type.
    workbook = openpyxl.Workbook()
    workbook.active.title = "S"
    for row in (["Field", "Type", "JSON Mapping"], ["a", "string", "$.a"],
                ["b", "string", '=CONCATENATE("$.",A3)']):
        workbook.active.append(row)
    saved = io.BytesIO()
    workbook.save(saved)
    record = build(saved.getvalue(), "xlsx", BASE, "mapping")
    assert record.counts["pairs"] == 1
    assert [(e["kind"], e["ref"]) for e in record.elements if e["state"] == "gap"] == [
        ("formula", "C3")]
    assert rows_of(record, "s")[3]["formulas"] == {"JSON Mapping": '=CONCATENATE("$.",A3)'}


def test_names_that_two_columns_share_stay_apart():
    rows = [["Field Name", "Source Value", "Field Name", None], ["a", "b", "c", "d"]]
    record = build(x.package({"S": x.worksheet(x.data(rows))}), "xlsx", BASE, "mapping")
    assert rows_of(record, "s")[2]["fields"] == {
        "Field Name": "a", "Source Value": "b", "Field Name (C)": "c", "D": "d"}


def test_a_table_record_keeps_every_cell_with_stable_row_ids_and_no_pairs():
    rows = {1: ["Step", "Action", "Expected Result"], 2: [1, "Open the widget", "It opens"],
            40: [2, LONG, True]}
    book = x.package({"Run": x.worksheet(x.data(rows)), "Run ": x.worksheet(x.data([["x"]])),
                      "gap-1": x.worksheet(x.data([["y"]]))})
    record = build(book, "xlsx", "acme/table/script@v1", "table")
    assert [r["id"].partition("#")[2] for r in record.rows] == [
        "run.r1", "run.r2", "run.r40", "run-2.r1", "sheet-3.r1"]
    last = rows_of(record, "run")[40]
    assert last["kind"] == "row" and "mapping" not in last
    assert last["fields"] == {"Step": "2", "Action": LONG, "Expected Result": "TRUE"}
    assert record.counts["pairs"] == 0 and record.checked["cells"] == [11, 11]


def test_formulas_formats_links_comments_and_hidden_places_stay_with_their_row():
    comments = (f'<comments xmlns="{x.MAIN}"><authors><author>Ann</author></authors><commentList>'
                '<comment ref="B2" authorId="0"><text><t>Check this</t></text></comment>'
                '<comment ref="A9" authorId="0"><text><t>Alone</t></text></comment>'
                "</commentList></comments>")
    body = x.worksheet(
        x.data({1: ["Step", "Count"],
                2: [x.cell("A2", 45292, style=x.DATE), x.cell("B2", 7, formula="3+4")],
                3: [x.cell("A3", 42, style=x.ZEROS), "hidden"]}, hidden=[3])
        + '<hyperlinks><hyperlink ref="A2" r:id="rId1"/></hyperlinks>',
        before='<cols><col min="2" max="2" hidden="1"/></cols>')
    book = x.package({"S": body}, states={"S": "hidden"}, parts={
        "xl/comments1.xml": comments,
        "xl/worksheets/_rels/sheet1.xml.rels": x.rels({
            "rId1": ("hyperlink", "https://widgets.invalid/a"),
            "rId2": ("comments", "../comments1.xml")}, external=["rId1"])})
    record = build(book, "xlsx", "acme/table/log@v1", "table")
    rows = rows_of(record, "s")
    assert rows[2]["fields"] == {"Step": "2024-01-01", "Count": "7"}
    assert rows[2]["stored"] == {"Step": "45292"}
    assert rows[2]["formulas"] == {"Count": "=3+4"}
    assert rows[2]["links"] == {"Step": "https://widgets.invalid/a"}
    assert rows[2]["comments"] == [{"column": "Count", "author": "Ann", "text": "Check this"}]
    assert rows[2]["hidden_columns"] == ["Count"]
    assert rows[3]["hidden"] is True and rows[3]["formats"] == {"Step": "00000"}
    # A comment on an empty cell keeps its row.
    assert rows[9]["fields"] == {} and rows[9]["comments"][0]["text"] == "Alone"
    (sheet,) = record.sheets
    assert sheet["state"] == "hidden" and sheet["hidden_columns"] == ["B:B"]
    assert [e["text"] for e in record.elements if e["kind"] == "comment"] == ["Check this",
                                                                             "Alone"]
    assert states(record, "gap") == []


def test_what_the_cells_do_not_hold_is_recorded_left_out_or_a_gap():
    book = parts_book(
        '<headerFooter><oddFooter>Internal</oddFooter></headerFooter>',
        parts={"xl/media/image1.png": b"\x89PNG\r\n\x1a\n"},
        workbook='<definedNames><definedName name="Colours">About!$A$1</definedName></definedNames>')
    record = build(book, "xlsx", BASE, "mapping")
    assert [(e["kind"], e["state"]) for e in record.elements
            if e["kind"] not in ("sheet", "row")] == [
        ("page footer", "left out"), ("defined name", "recorded"), ("picture", "gap")]
    footer = next(e for e in record.elements if e["kind"] == "page footer")
    assert (footer["actor"], footer["text"], footer["sheet"]) == (
        "code", "Internal", "widget-fields")
    assert record.notes == [{"id": f"{BASE}#note-1", "kind": "defined name",
                             "text": "Colours = About!$A$1"}]


def test_mapping_values_in_a_row_that_names_no_field_are_a_gap():
    rows = [["Source Field", "Target Field"], ["a", "b"], [None, "c", "extra"]]
    record = build(x.package({"S": x.worksheet(x.data(rows))}), "xlsx", BASE, "mapping")
    (gap,) = [e for e in record.elements if e["state"] == "gap"]
    assert (gap["kind"], gap["row"]) == ("pair", f"{BASE}#s.r3")
    assert "names no field" in gap["reason"]
    assert rows_of(record, "s")[3]["fields"] == {"Target Field": "c", "C": "extra"}


def test_a_header_read_from_its_shape_waits_for_a_decision():
    book = x.package({"S": x.worksheet(x.data(SHAPE_ONLY))})
    record = build(book, "xlsx", BASE, "mapping")
    (gap,) = [e for e in record.elements if e["state"] == "gap"]
    assert (gap["kind"], gap["row"]) == ("header-row", f"{BASE}#s.r1")
    assert gap["reason"].startswith("waits for a decision:") and "shape only" in gap["reason"]
    (question,) = record.questions
    assert (question.kind, question.sheet, question.row) == ("header-row", 0, 1)
    assert question.state["row"] == {"row": 1, "cells": {"A": "Gadget", "B": "Cog", "C": "Colour"}}
    assert [r["cells"]["A"] for r in question.state["rows_after"]] == ["g-1", "g-2"]
    assert record.counts["open_questions"] == 1
    table = build(book, "xlsx", BASE, "table")
    assert [q.kind for q in table.questions] == ["header-row"]
    # A table record makes no mapping pair, so nothing that it asks may speak of one.
    ((_, reason),) = states(table, "gap")
    assert "shape only" in reason and "pair" not in reason + table.questions[0].why


@pytest.mark.parametrize(("answer", "pairs", "gaps"), [
    ("mapping", 4, []),
    ("columns", 0, ["no sheet has a header row that names a field and a mapping column"]),
    ("none", 0, ["claude says that row 1 names no columns",
                 "no sheet has a header row that names a field and a mapping column"]),
])
def test_the_answer_on_a_header_row_decides_its_pairs(answer, pairs, gaps):
    book = x.package({"S": x.worksheet(x.data(SHAPE_ONLY))})
    verdicts = {("header-row", 0, 1): Verdict("d-0001", answer, "claude")}
    record = build(book, "xlsx", BASE, "mapping", verdicts)
    assert record.counts["pairs"] == pairs and record.checked["pairs"] == [pairs, pairs]
    found = [reason for _, reason in states(record, "gap")]
    assert len(found) == len(gaps)
    assert all(reason.startswith(start) for reason, start in zip(found, gaps, strict=True))
    assert (record.questions, record.decisions) == ([], {"d-0001": answer})


def named_only(fmt: str) -> bytes:
    rows = [["Field", "Type", "JSON Mapping"], ["a", "string", "x"], ["b"], ["c", "string", "z"]]
    if fmt == "csv":
        return "".join(",".join(row) + "\n" for row in rows).encode()
    return x.package({"S": x.worksheet(x.data(rows))})


@pytest.mark.parametrize("fmt", ["xlsx", "csv"])
def test_a_row_that_holds_only_a_field_name_is_listed_until_decided(fmt):
    base, sheet = BASE, "csv" if fmt == "csv" else "s"
    record = build(named_only(fmt), fmt, base, "mapping")
    assert (record.counts["field_rows"], record.counts["title_rows"]) == (2, 1)
    (gap,) = [e for e in record.elements if e["state"] == "gap"]
    assert (gap["kind"], gap["row"]) == ("title-row", f"{base}#{sheet}.r3")
    assert gap["reason"].startswith("waits for a decision:")
    (question,) = record.questions
    assert question.state["row"] == {"row": 3, "cells": {"A": "b"}}
    assert question.state["header"]["cells"]["C"] == "JSON Mapping"


@pytest.mark.parametrize(("answer", "kind", "fields", "section"), [
    ("field", "field", 3, None),
    ("title", "section", 2, "b"),
])
def test_the_answer_on_such_a_row_makes_it_a_field_or_a_title(answer, kind, fields, section):
    verdicts = {("title-row", 0, 3): Verdict("d-0001", answer, "jev")}
    record = build(named_only("xlsx"), "xlsx", BASE, "mapping", verdicts)
    rows = rows_of(record, "s")
    assert (rows[3]["kind"], rows[4].get("section")) == (kind, section)
    assert record.counts["field_rows"] == fields
    assert states(record, "gap") == []
    element = next(e for e in record.elements if e["id"] == f"{BASE}#s.r3")
    assert (element["actor"], element["decision"]) == ("jev", "d-0001")
    assert element["reason"] == f"read as a {answer}: jev says so"


@pytest.mark.parametrize("fmt", ["xlsx", "csv"])
def test_the_check_finds_a_field_row_that_the_layout_drops_without_a_word(monkeypatch, fmt):
    real = writer.layout

    def silent(*args, **kwargs):
        found = real(*args, **kwargs)
        return replace(found, rows=tuple(replace(row, doubt=False) for row in found.rows))

    monkeypatch.setattr(writer, "layout", silent)
    record = build(named_only(fmt), fmt, BASE, "mapping")
    (gap,) = [e for e in record.elements if e["state"] == "gap"]
    assert (gap["kind"], gap["ref"]) == ("field row", "A3")
    assert "no question about it" in gap["reason"]


@pytest.mark.parametrize(("rows", "closed", "kind", "row"), [
    ([["Field", "Type", "JSON Mapping"], ["a", "string", "x"], ["Zeta password"]], False,
     "title-row", 3),
    (SHAPE_ONLY, True, "header-row", 1),
])
def test_a_question_that_no_model_may_see_waits_for_a_person(rows, closed, kind, row):
    book = x.package({"S": x.worksheet(x.data(rows))})
    record = build(book, "xlsx", BASE, "mapping", closed=closed)
    (question,) = record.questions
    assert (question.kind, question.row, question.state) == (kind, row, None)
    # Asked before and not answered yet, it still waits for the person.
    again = build(book, "xlsx", BASE, "mapping", {(kind, 0, row): Verdict("d-0001")}, closed)
    assert again.questions == []
    for built in (record, again):
        (gap,) = [e for e in built.elements if e["state"] == "gap"]
        assert gap["reason"].startswith("waits for a person:")
        assert "no model is asked" in gap["reason"]
        assert built.counts["open_questions"] == 1
    assert "Zeta" not in question.why + gap["reason"]


def test_a_sheet_of_columns_without_a_header_is_a_gap_of_a_mapping_record():
    numbers = [["1", "2", "3"], ["4", "5", "6"], ["7", "8", "9"]]
    book = x.package({"Map": x.worksheet(x.data([["Source Field", "Target Field"], ["a", "b"]])),
                      "Numbers": x.worksheet(x.data(numbers))})
    record = build(book, "xlsx", BASE, "mapping")
    (gap,) = [e for e in record.elements if e["state"] == "gap"]
    assert gap["sheet"] == "numbers" and "no header row" in gap["reason"]


# -- the check against the source ---------------------------------------------------------------

def every_kind_of_value() -> bytes:
    body = x.worksheet(x.data([
        ["Source Field", "Target Field", "Rule"],
        ["a", 50, True],
        ["b", x.cell("B3", "#REF!", kind="e"), x.cell("C3", "0.10000000000000001", kind="n")],
        ["c", x.cell("B4", 45292, style=x.DATE), x.cell("C4", 45292.5, style=x.DATETIME)],
        ["d", x.cell("B5", 0.75, style=x.TIME), x.cell("C5", 1.5, style=x.DURATION)],
        ["e", x.cell("B6", 3, formula="1+2"), "a_x000D_b _x005F_x000D_"],
        ["f", x.cell("B7", "2024-03-01T00:00:00", kind="d"), "   "],
        ["g", x.cell("B8", "12345678901234567890", kind="n"), x.cell("C8", 9e9, style=x.DATE)],
        ["h", x.cell("B9", 0, kind="s"), LONG],
    ]), before='<dimension ref="A1"/>')
    return x.package({"S": body}, shared=["<si><r><t>Rich </t></r><r><t>text</t></r></si>"])


def test_the_second_reader_agrees_on_every_kind_of_value():
    record = build(every_kind_of_value(), "xlsx", BASE, "mapping")
    assert [e for e in record.elements if e["state"] == "gap"] == []
    assert record.checked["cells"] == [27, 27]
    assert record.checked["pairs"] == [15, 15]


def damaged(monkeypatch, reader, damage):
    real = getattr(read, reader)

    def broken(data):
        book = real(data)
        damage(book.sheets[0].cells)
        return book

    monkeypatch.setattr(read, reader, broken)


@pytest.mark.parametrize(("damage", "ref", "reason"), [
    (lambda cells: cells[2].pop(2), "B2", "the record lacks a cell of the source"),
    (lambda cells: cells[2].update({2: "cut"}), "B2", "the record differs from the source"),
    (lambda cells: cells[2].update({3: "made up"}), "C2", "the source holds no such cell"),
])
def test_a_cell_that_differs_from_the_source_is_a_gap(monkeypatch, damage, ref, reason):
    damaged(monkeypatch, "read_xlsx", damage)
    book = x.package({"S": x.worksheet(x.data([["Source Field", "Target Field"], ["a", "b"]]))})
    record = build(book, "xlsx", BASE, "mapping")
    gap = next(e for e in record.elements if e["state"] == "gap" and e["kind"] == "cell")
    assert (gap["ref"], gap["reason"], gap["row"]) == (ref, reason, f"{BASE}#s.r2")
    ok, total = record.checked["cells"]
    assert ok < total


def test_a_pair_that_the_record_lost_is_a_gap(monkeypatch):
    damaged(monkeypatch, "read_xlsx", lambda cells: cells[2].pop(2))
    book = x.package({"S": x.worksheet(x.data([["Source Field", "Target Field"], ["a", "b"]]))})
    record = build(book, "xlsx", BASE, "mapping")
    assert record.checked["pairs"] == [0, 1]
    # The row that the record read holds only the field name, so it is also a question.
    assert [e["kind"] for e in record.elements if e["state"] == "gap"] == [
        "title-row", "cell", "pair"]


@pytest.mark.parametrize(("data", "fmt"), [
    (x.package({"S": x.worksheet(x.data([["Source Field", "Target Field"], ["a", "PartKey"]]))}),
     "xlsx"),
    (b"Source Field,Target Field\na,PartKey\n", "csv"),
])
def test_a_row_that_the_record_writes_wrongly_is_a_gap(monkeypatch, data, fmt):
    real = writer._Builder.cell

    def cut(self, number, place):
        text, found = real(self, number, place)
        return (text[:4] if place == (2, 2) else text), found

    monkeypatch.setattr(writer._Builder, "cell", cut)
    record = build(data, fmt, BASE, "mapping")
    assert record.checked["pairs"] == [0, 1]
    assert record.checked["cells"] == [3, 4]
    assert {"cell", "pair"} <= {e["kind"] for e in record.elements if e["state"] == "gap"}


def test_a_second_reader_that_fails_leaves_a_gap_and_nothing_confirmed(monkeypatch):
    def refuse(*args, **kwargs):
        raise KeyError("invented")

    monkeypatch.setattr(check.openpyxl, "load_workbook", refuse)
    record = build(parts_book(), "xlsx", BASE, "mapping")
    assert record.checked == {"sheets": [0, 2], "cells": [0, 39], "pairs": [0, 7]}
    assert [e["kind"] for e in record.elements if e["state"] == "gap"] == ["check"]


def test_a_csv_mapping_record_is_checked_against_its_text():
    data = b'Source Field,Target Field,Rule\r\nid,PartId,"copy, then ""trim""\nit"\r\n'
    record = build(data, "csv", BASE, "mapping")
    assert rows_of(record, "csv")[2]["fields"] == {
        "Source Field": "id", "Target Field": "PartId", "Rule": 'copy, then "trim"\nit'}
    assert record.checked == {"sheets": [1, 1], "cells": [6, 6], "pairs": [2, 2]}
    assert states(record, "gap") == []


@pytest.mark.parametrize("damage", [
    lambda cells: cells[2].pop(2),
    lambda cells: cells[2].update({2: "Part"}),
    lambda cells: cells.pop(2),
])
def test_text_of_a_csv_file_that_no_cell_holds_is_a_gap(monkeypatch, damage):
    damaged(monkeypatch, "read_delimited", damage)
    record = build(b"Source Field,Target Field\nid,PartId\n", "csv", BASE, "mapping")
    assert any("text of the source" in reason for _, reason in states(record, "gap"))


# -- secrets ------------------------------------------------------------------------------------

PASSWORD = "Wq7!zelPhurb"
TOKEN = "ghp_" + "a1B2c3D4" * 5


def test_no_secret_reaches_any_part_of_a_record():
    comments = (f'<comments xmlns="{x.MAIN}"><authors><author>Ann</author></authors><commentList>'
                f'<comment ref="A2" authorId="0"><text><t>password: {PASSWORD}</t></text>'
                "</comment></commentList></comments>")
    body = x.worksheet(
        x.data([
            ["Source Field", "Target Field", "Note"],
            ["login", f"Authorization: Bearer {TOKEN}", x.cell("C2", "ok", formula=f'"{TOKEN}"')],
            ["copy", PASSWORD, "the same value again"],
            [],
            ["Host", "User", "Password"],
            ["widgets.invalid", "robot", "Zelphurb"],
        ]) + '<hyperlinks><hyperlink ref="A2" r:id="rId1"/></hyperlinks>'
        + f"<headerFooter><oddHeader>token: {TOKEN}</oddHeader></headerFooter>")
    book = x.package({"S": body, f"key {TOKEN}": x.worksheet(x.data([["a"]]))}, parts={
        "xl/comments1.xml": comments,
        "xl/worksheets/_rels/sheet1.xml.rels": x.rels({
            "rId1": ("hyperlink", f"https://robot:{PASSWORD}@widgets.invalid/x"),
            "rId2": ("comments", "../comments1.xml")}, external=["rId1"])})
    record = build(book, "xlsx", BASE, "mapping")
    held = everything(record)
    for secret in (PASSWORD, TOKEN, "Zelphurb"):
        assert secret not in held
    rows = rows_of(record, "s")
    assert rows[2]["fields"]["Target Field"] == "Authorization: Bearer [masked]"
    assert rows[3]["fields"]["Target Field"] == "[masked]"
    assert rows[6]["fields"] == {"Host": "widgets.invalid", "User": "robot",
                                 "Password": "[masked]"}
    masked = [e for e in record.elements if e["kind"] == "masked value"]
    assert masked and all(e["state"] == "left out" and e["actor"] == "code" for e in masked)
    assert {e["location"] for e in masked} >= {f"{BASE}#s.r2", f"{BASE}#s.r3", f"{BASE}#s.r6"}
    # The check reads the values before they are masked.
    assert record.checked["cells"][0] == record.checked["cells"][1]
    verify_elements(record.elements)


@pytest.mark.parametrize("formula", [
    '"password="&"{}"',
    'CONCATENATE("pwd=","{}")',
    'CONCATENATE("password: ", "{}")',
    '"pass"&"word="&"{}"',
    '"Say ""hi"", password="&"{}"',
])
def test_a_password_that_a_formula_builds_from_its_strings_never_reaches_a_record(formula):
    rows = [["Field", "Type", "JSON Mapping"],
            ["a", "string", x.cell("C2", formula=formula.format(PASSWORD))],
            ["b", "string", PASSWORD]]
    book = x.package({"S": x.worksheet(x.data(rows))},
                     workbook=f'<definedNames><definedName name="Login">'
                              f"{escape(formula.format(PASSWORD))}</definedName></definedNames>")
    record = build(book, "xlsx", BASE, "mapping")
    assert PASSWORD not in everything(record)
    # The gap of the formula and the copy in another cell stay listed, without the value.
    assert any(e["kind"] == "formula" for e in record.elements if e["state"] == "gap")
    assert rows_of(record, "s")[3]["fields"]["JSON Mapping"] == "[masked]"


def test_a_quote_of_a_failed_check_is_masked(monkeypatch):
    damaged(monkeypatch, "read_xlsx", lambda cells: cells[2].pop(2))
    book = x.package({"S": x.worksheet(x.data([
        ["Source Field", "Password"], ["a", PASSWORD], ["b", PASSWORD]]))})
    assert PASSWORD not in everything(build(book, "xlsx", BASE, "mapping"))


def test_field_names_of_a_mapping_are_not_taken_for_secrets():
    rows = [HEADER, ["Password", "string", "User password", "false", None, "userPassword",
                     "accessToken"],
            ["AuthToken", "string", "Token", "false", None, "NA", "token"]]
    record = build(x.package({"S": x.worksheet(x.data(rows))}), "xlsx", BASE, "mapping")
    assert [r["fields"]["Field"] for r in record.rows[1:]] == ["Password", "AuthToken"]
    assert "[masked]" not in everything(record)


def test_columns_whose_labels_would_clash_keep_every_cell():
    rows = [["Value (C)", "Value", "Value", "Value (C) (D)", "Value (C)"],
            ["one", "two", "three", "four", "five"]]
    record = build(x.package({"S": x.worksheet(x.data(rows))}), "xlsx", BASE, "table")
    fields = record.rows[1]["fields"]
    assert list(fields.values()) == ["one", "two", "three", "four", "five"]


def test_part_numbers_are_not_taken_for_a_password_and_its_value():
    rows = [["Item", "Long Part No.", "Preferred Item"],
            ["COG168-1#00", "WX8-168TY2CL23K70PW", "COG168-1#00"],
            ["BOLT-7", None, "COG168-1#00"]]
    record = build(x.package({"S": x.worksheet(x.data(rows))}), "xlsx", BASE, "table")
    assert [r["fields"]["Preferred Item"] for r in record.rows[1:]] == ["COG168-1#00"] * 2
    assert "[masked]" not in everything(record)


@pytest.mark.parametrize("header", [["Step", "Request", "Result"], SHAPE_ONLY[0]])
def test_a_session_id_in_a_quoted_cookie_field_never_reaches_a_record_or_a_question(header):
    # A sheet that logs a request holds its headers as JSON.
    session = "7c1e9a04-5b2d-4f86-9c3a-d18e60b4a725"
    logged = ('{\n  "accept": "*/*",\n  "cookie": "theme=dark; x_JSESSIONID=' + session
              + '",\n  "host": "widgets.invalid"\n}')
    rows = [header, ["one", logged, "ok"], ["two", "no headers", "ok"], ["three", "none", "ok"]]
    record = build(x.package({"S": x.worksheet(x.data(rows))}), "xlsx", BASE, "table")
    held = everything(record)
    assert session not in held
    assert session not in json.dumps([q.state for q in record.questions])
    assert '\\"cookie\\": \\"[masked]\\"' in held and "widgets.invalid" in held


def test_a_secret_that_the_pem_marker_names_never_reaches_a_record():
    key = s.pem()
    record = build(x.package({"S": x.worksheet(x.data([["a"], [key]]))}), "xlsx", BASE, "table")
    assert s.SECRET[:40] not in everything(record)
