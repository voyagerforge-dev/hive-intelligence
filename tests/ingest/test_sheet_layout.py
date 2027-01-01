"""Which row of a sheet names its columns, which columns hold mapping values, and what each row is.

All headers and rows are invented.
"""
import pytest

from hive.ingest.sheets.layout import FIELD, HEADER, PREAMBLE, ROW, SECTION, Judged, layout


def cells(*rows):
    """{row: {column: value}} from rows of values, counted from 1."""
    return {number: held for number, row in enumerate(rows, 1)
            if (held := {c: v for c, v in enumerate(row, 1) if v is not None})}


def kinds(found):
    return {row.number: row.kind for row in found.rows}


COLUMNS = ["Field", "Type", "Description", "Required?", "MinLength", "MaxLength", "Read Only",
           "Sample Values", "Augmented Copy", "Customer Values", "Store Name",
           "Customer Mapping Comments", "JSON Mapping", "Gizmo to confirm", "Vendor to verify",
           "Gadget Trigger", "Note"]


def test_the_header_row_may_come_after_a_few_rows_of_the_table():
    found = layout(cells(
        ["type"],
        ["Widget Header"],
        ["Widget", "string", "Widget", "True", "0", "50", None, None, None, None, None, None, "W1"],
        ["Cog", "string", "Cog", "False", "0", "50"],
        COLUMNS,
        ["Cog list (one)"],
        ["PartId", "string", "Part id", "false", "0", "50", None, None, None, "P", "PART", "c",
         "partId"],
        ["Weight", "number", "Weight"],
    ), mapping=True)
    (header,) = found.headers
    assert (header.row, header.found_by, header.key) == (5, "names", 1)
    # Every column is a mapping column unless it names the field or describes it.
    assert [header.columns[c] for c in header.mapping] == [
        "Customer Values", "Store Name", "Customer Mapping Comments", "JSON Mapping",
        "Gadget Trigger"]
    assert kinds(found) == {1: SECTION, 2: SECTION, 3: FIELD, 4: FIELD, 5: HEADER, 6: SECTION,
                            7: FIELD, 8: FIELD}
    assert {r.number: r.section for r in found.rows if r.kind == FIELD} == {
        3: 2, 4: 2, 7: 6, 8: 6}


def test_rows_above_the_header_that_do_not_have_its_shape_stay_a_preamble():
    found = layout(cells(
        ["Widget mapping"],
        ["Service", "POST /widgets"],
        ["Version", "3"],
        [],
        ["Source Field", "Type", "Target Field"],
        ["a", "string", "b"],
    ), mapping=True)
    assert kinds(found) == {1: SECTION, 2: PREAMBLE, 3: PREAMBLE, 5: HEADER, 6: FIELD}


@pytest.mark.parametrize(("header", "key", "mapping"), [
    (["Source Field Name", "Destination Field Name", "Transformation"], "Source Field Name",
     ["Destination Field Name", "Transformation"]),
    (["#", "XML Field", "GADGET Field", "Field Type", "Value", "Notes"], "XML Field",
     ["GADGET Field", "Value"]),
    (["Message Attribute", "Description", "Max. Length", "STOCK_CHECK", "MOVE_PART"],
     "Message Attribute", ["STOCK_CHECK", "MOVE_PART"]),
    (["Field Name", "Source Value", "Destination Value"], "Field Name",
     ["Source Value", "Destination Value"]),
    (["f", "Type", "Description", "Customer Values", "Depot copy"], "f",
     ["Customer Values", "Depot copy"]),
    (["Field", "Type", "North and South Depot JSON Mapping ", "Gadget Customer Mappring Comments"],
     "Field", ["North and South Depot JSON Mapping ", "Gadget Customer Mappring Comments"]),
])
def test_the_key_column_and_the_mapping_columns(header, key, mapping):
    found = layout(cells(header, ["v"] * len(header)), mapping=True)
    (read,) = found.headers
    assert read.columns[read.key] == key
    assert [read.columns[c] for c in read.mapping] == mapping


@pytest.mark.parametrize("header", [
    ["Parameter", "Description", "Required", "Default"],
    ["Step", "Action", "Expected Result"],
    ["Case", "Case Detail", "Page No", "Comments"],
])
def test_a_header_that_names_no_mapping_makes_no_pairs(header):
    found = layout(cells(header, ["a"] * len(header)), mapping=True)
    assert [(h.found_by, h.mapping) for h in found.headers] == [("names", ())]
    assert kinds(found) == {1: HEADER, 2: ROW}


def test_each_table_of_a_sheet_has_its_own_header():
    found = layout(cells(
        ["Query Parameters"],
        ["Parameter", "Description", "Required", "Default"],
        ["profile", "Profile", "false"],
        ["Body"],
        ["Parameter", "Description", "Required", "Schema"],
        ["data", "Data", "true", "Widget"],
    ), mapping=False)
    assert [h.row for h in found.headers] == [2, 5]
    assert {r.number: r.header.columns[4] for r in found.rows if r.kind == ROW} == {
        3: "Default", 4: "Default", 6: "Schema"}


def test_a_data_row_that_uses_the_words_of_a_header_is_no_header():
    found = layout(cells(
        ["Field", "Type", "Description", "JSON Mapping"],
        ["Type", "string", "Description", "Field mapping of the type"],
        ["Status", "Name", "a longer description of this status"],
    ), mapping=True)
    assert [h.row for h in found.headers] == [1]
    assert kinds(found) == {1: HEADER, 2: FIELD, 3: FIELD}


def test_an_unknown_header_row_is_read_from_its_shape_and_makes_no_pairs():
    found = layout(cells(["Gadget", "Cog", "Colour"], ["g-1", "c-9", "teal"]), mapping=True)
    (header,) = found.headers
    assert (header.row, header.found_by, header.mapping) == (1, "shape", ())


@pytest.mark.parametrize("rows", [
    [["URL", "POST /widgets"], ["Consumes", "application/json"]],
    [["{"], ['"a": 1'], ["}"]],
    [["1", "2", "3"], ["4", "5", "6"]],
    [["Gadget", "Cog", "Colour"]],
    [["Gadget", "Gadget", "Gadget"], ["g", "c", "t"]],
])
def test_a_sheet_without_a_header_row_has_none(rows):
    found = layout(cells(*rows), mapping=False)
    assert found.headers == ()
    assert {r.kind for r in found.rows} == {ROW}


def test_a_table_sheet_has_rows_and_no_fields():
    found = layout(cells(["Source Field", "Target Field"], ["a", "b"]), mapping=False)
    assert kinds(found) == {1: HEADER, 2: ROW}
    assert found.headers[0].mapping == ()


def test_a_row_with_inherited_values_is_no_section():
    own = cells(["Field", "Type", "JSON Mapping"], ["PartId", "string", "a"], [None, None, "b"])
    full = {**own, 3: {1: "PartId", 3: "b"}}
    found = layout(full, own=own, mapping=True)
    assert kinds(found) == {1: HEADER, 2: FIELD, 3: FIELD}


@pytest.mark.parametrize(("row", "merges", "judged", "kind", "doubt"), [
    (["b"], (), Judged(), SECTION, True),
    (["b"], (), Judged(fields=frozenset({3})), FIELD, True),
    (["A title"], ((3, 1, 3, 3),), Judged(), SECTION, False),
])
def test_a_row_with_only_a_field_name_is_doubted_unless_it_is_merged_across(
        row, merges, judged, kind, doubt):
    found = layout(cells(["Field", "Type", "JSON Mapping"], ["a", "string", "x"], row),
                   mapping=True, merges=merges, judged=judged)
    last = found.rows[-1]
    assert (last.kind, last.doubt) == (kind, doubt)


def test_a_title_outside_the_field_column_is_not_doubted():
    found = layout(cells(
        ["Type", "Field", "JSON Mapping"], ["string", "a", "x"], ["A title"]), mapping=True)
    last = found.rows[-1]
    assert (last.kind, last.doubt) == (SECTION, False)


def test_of_two_columns_that_name_the_field_the_one_that_is_filled_is_the_key():
    found = layout(cells(
        ["Gadget Field Name (Prod)", "Gadget Field Name (Test)", "Type", "JSON Mapping"],
        [None, "summary", "text", "a"],
        ["c1", "owner", "text", "b"],
        [None, "place", "text", "c"],
    ), mapping=True)
    (header,) = found.headers
    assert (header.key, [header.columns[c] for c in header.mapping]) == (
        2, ["Gadget Field Name (Prod)", "JSON Mapping"])
