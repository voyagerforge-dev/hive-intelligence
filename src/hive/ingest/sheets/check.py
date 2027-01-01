"""The content check of a spreadsheet record: every cell verbatim, and every mapping pair in one
row, compared with the source.

An XLSX file is read a second time by openpyxl, and the pairs of a mapping sheet are counted from
the values of that reading. A delimited file is not parsed a second time: a walk over its text,
decoded and split as the reader of the record does it, looks for each cell of the record. Its pairs
are counted from the cells of that reader, so their total is not an independent count of the
source, and a pair counts as found only if the walk confirms both its cells. Each pair must stand
in one row of the record. A difference is a finding, never a silent loss. The check reads the
values before they are masked.

The rows that name a field are also counted from the source alone, without the reading of the
layout: each row below a mapping header that holds a value in its field column must be a field row
of the record, a title merged across columns, or a row that the record asks a judge about.
"""
from __future__ import annotations

import io
import warnings
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from datetime import date, time, timedelta

import openpyxl
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, from_excel, from_ISO8601

from hive.ingest.sheets import read
from hive.ingest.sheets.layout import FIELD, Header, Judged, layout, merged_across

Cells = dict[int, dict[int, str]]
Place = tuple[int, int]

_LACKS = "the record lacks a cell of the source"
_DIFFERS = "the record differs from the source"
_MADE = "the source holds no such cell"
_PAIR = "the record does not hold this pair of the source in one row"
_UNSAID = ("the source holds a value in the field column of this row, but the record holds no "
           "field row for it and no question about it")


@dataclass(frozen=True)
class Finding:
    kind: str
    reason: str
    sheet: int | None = None
    row: int | None = None
    column: int | None = None


@dataclass
class Checked:
    # {what: [found in the record, counted in the source]}
    counts: dict[str, list[int]]
    findings: list[Finding]


@dataclass(frozen=True)
class Stated:
    """What a record says of the rows of one sheet."""

    headers: Sequence[Header]
    # The rows that the record holds as field rows, or asks a judge about.
    accounted: AbstractSet[int]
    judged: Judged


def inherited(cells: Mapping[int, Mapping[int, str]],
              merges: Sequence[tuple[int, int, int, int]]) -> dict[Place, Place]:
    """{place: the cell whose value it takes}: the rows of a range that is merged down a column
    take the value of its first cell. A row that holds nothing of its own takes nothing."""
    numbers = sorted(cells)
    found: dict[Place, Place] = {}
    for top, left, bottom, _ in merges:
        if bottom <= top or left not in cells.get(top, {}):
            continue
        for number in numbers[bisect_right(numbers, top):bisect_right(numbers, bottom)]:
            if left not in cells[number]:
                found[number, left] = (top, left)
    return found


def with_inherited(cells: Mapping[int, Mapping[int, str]],
                   taken: Mapping[Place, Place]) -> Cells:
    """The cells of a sheet with the inherited values in their rows."""
    rows = {number: dict(held) for number, held in cells.items()}
    for (row, column), (top, left) in taken.items():
        rows[row][column] = cells[top][left]
    for number in {row for row, _ in taken}:
        rows[number] = dict(sorted(rows[number].items()))
    return rows


# -- XLSX ---------------------------------------------------------------------------------------

def _shown(value: object) -> str:
    """A value of the second reader as text, as far as the layout of a sheet needs it."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return read.number_text(repr(value))
    if isinstance(value, (date, time)):
        return value.isoformat()
    return str(value)


def _same(value: object, held: str, sheet: read.Sheet, place: Place, date1904: bool) -> bool:
    """Whether the record holds the value that the second reader read."""
    if isinstance(value, bool):
        return held == _shown(value)
    if isinstance(value, str):
        if value == held or read.unescape(value) == held:
            return True
        # A date past the range of dates stays the stored number.
        return value == "#VALUE!" and place in sheet.formats
    if isinstance(value, (int, float)):
        try:
            return float(held) == float(value)
        except ValueError:
            return False
    stored = sheet.raw.get(place)
    if stored is not None:
        epoch = MAC_EPOCH if date1904 else WINDOWS_EPOCH
        try:
            return bool(from_excel(float(stored), epoch,
                                   timedelta=isinstance(value, timedelta)) == value)
        except (OverflowError, ValueError):
            return False
    try:  # a cell that stores an ISO date
        return bool(from_ISO8601(held) == value)
    except ValueError:
        return False


def _unsaid(number: int, sheet: read.Sheet, source: Cells, stated: Stated,
            findings: list[Finding]) -> None:
    """Look for each row of the source that names a field in what the record says."""
    for row, cells in source.items():
        above = [header for header in stated.headers if header.row <= row]
        if not above or above[-1].row == row or row in stated.accounted:
            continue
        key = above[-1].key
        if (key is not None and cells.get(key, "").strip()
                and not merged_across(sheet.merges, row, key)):
            findings.append(Finding("field row", _UNSAID, number, row, key))


def _pairs(number: int, sheet: read.Sheet, source: Cells, confirmed: set[Place],
           record: Cells, judged: Judged, found: list[int], findings: list[Finding]) -> None:
    """Count the pairs of the source, and look for each in one row of the record."""
    taken = inherited(source, sheet.merges)
    rows = with_inherited(source, taken)
    own_record = with_inherited(sheet.cells, inherited(sheet.cells, sheet.merges))
    for row in layout(rows, mapping=True, own=source, merges=sheet.merges, judged=judged).rows:
        header = row.header
        if row.kind != FIELD or header is None or header.key is None:
            continue
        values = {c for c, v in rows[row.number].items() if v.strip()}
        if header.key not in values:
            continue
        for column in header.mapping:
            if column not in values:
                continue
            found[1] += 1
            held = record.get(row.number, {})
            both = all(
                taken.get((row.number, c), (row.number, c)) in confirmed
                and c in held and held[c] == own_record.get(row.number, {}).get(c)
                for c in (header.key, column))
            if both:
                found[0] += 1
            else:
                findings.append(Finding("pair", _PAIR, number, row.number, column))


def check_xlsx(data: bytes, book: read.Book, records: Sequence[Cells], mapping: bool,
               stated: Sequence[Stated]) -> Checked:
    """`records` holds, for each sheet of `book`, the cells as the rows of the record write them,
    each masked cell as it was read."""
    counts = {"sheets": [0, 0], "cells": [0, 0], "pairs": [0, 0]}
    findings: list[Finding] = []
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # about parts that it skips; the record lists them
            source = openpyxl.load_workbook(
                io.BytesIO(data), read_only=True, data_only=True, keep_links=False)
            sheets = source.worksheets
            counts["sheets"][1] = len(sheets)
            if [read.unescape(s.title) for s in sheets] != [s.name for s in book.sheets]:
                raise ValueError("the sheets differ")
            for number, (worksheet, sheet) in enumerate(zip(sheets, book.sheets, strict=True)):
                counts["sheets"][0] += 1
                confirmed: set[Place] = set()
                values: Cells = {}
                seen: set[Place] = set()
                worksheet.reset_dimensions()  # the dimension that a file declares may be wrong
                for cells in worksheet.iter_rows():
                    for cell in cells:
                        value = cell.value
                        if value is None or value == "":
                            continue
                        place = (cell.row, cell.column)
                        seen.add(place)
                        counts["cells"][1] += 1
                        if mapping:
                            values.setdefault(cell.row, {})[cell.column] = read.unescape(
                                _shown(value))
                        held = records[number].get(cell.row, {}).get(cell.column)
                        if held is None:
                            findings.append(Finding("cell", _LACKS, number, *place))
                        elif _same(value, held, sheet, place, book.date1904):
                            counts["cells"][0] += 1
                            if mapping:
                                confirmed.add(place)
                        else:
                            findings.append(Finding("cell", _DIFFERS, number, *place))
                taken = inherited(sheet.cells, sheet.merges)
                for row, held_row in records[number].items():
                    for column in held_row:
                        if (row, column) not in seen and (row, column) not in taken:
                            counts["cells"][1] += 1
                            findings.append(Finding("cell", _MADE, number, row, column))
                if mapping:
                    _pairs(number, sheet, values, confirmed, records[number],
                           stated[number].judged, counts["pairs"], findings)
                    _unsaid(number, sheet, values, stated[number], findings)
            source.close()
    except Exception as error:  # noqa: BLE001 - openpyxl raises many types on hostile bytes
        return _unchecked(book, records, mapping, stated, f"{type(error).__name__}")
    return Checked(counts, findings)


def _unchecked(book: read.Book, records: Sequence[Cells], mapping: bool,
               stated: Sequence[Stated], why: str) -> Checked:
    """What a record counts when no second reading of its source can be made."""
    cells = sum(len(row) for sheet in book.sheets for row in sheet.cells.values())
    pairs = 0
    if mapping:
        for sheet, record, said in zip(book.sheets, records, stated, strict=True):
            for row in layout(record, mapping=True, own=sheet.cells, merges=sheet.merges,
                              judged=said.judged).rows:
                header = row.header
                if row.kind == FIELD and header and header.key in record[row.number]:
                    pairs += sum(bool(record[row.number].get(c, "").strip())
                                 for c in header.mapping)
    return Checked(
        {"sheets": [0, len(book.sheets)], "cells": [0, cells], "pairs": [0, pairs]},
        [Finding("check", f"the second reader cannot read the workbook ({why}): the record is "
                          "not compared with the source")])


# -- delimited text -----------------------------------------------------------------------------

def check_delimited(data: bytes, book: read.Book, records: Sequence[Cells], mapping: bool,
                    stated: Sequence[Stated]) -> Checked:
    """Walk the text of the file: each value of the record must stand in it, in order, and
    between them only delimiters, quotes and line breaks. Where other text stands between two
    values, neither of them counts as found, because either may have lost it."""
    text = read.decode(data)
    allowed = {read.delimiter(text), '"', "\r", "\n"}
    sheet, record = book.sheets[0], records[0]
    findings: list[Finding] = []
    found: set[Place] = set()
    total, at = 0, 0
    previous: Place | None = None

    def unheld(row: int | None, column: int | None) -> None:
        findings.append(Finding("cell", "text of the source that no cell of the record holds", 0,
                                row, column))

    for row in sorted(record):
        for column, value in record[row].items():
            total += 1
            places = []
            for written in (value.replace('"', '""'), value):
                start = text.find(written, at)
                if start >= 0:
                    places.append((start, start + len(written)))
            if not places:
                findings.append(Finding("cell", _MADE, 0, row, column))
                continue
            clean = [p for p in places if set(text[at:p[0]]) <= allowed]
            start, end = min(clean or places)
            if clean:
                found.add((row, column))
            else:
                unheld(row, column)
                found.discard(previous or (row, column))
            previous, at = (row, column), end
    if not set(text[at:]) <= allowed:
        unheld(None, None)
        if previous:
            found.discard(previous)
    pairs = [0, 0]
    if mapping:
        _pairs(0, sheet, sheet.cells, found, record, stated[0].judged, pairs, findings)
        _unsaid(0, sheet, sheet.cells, stated[0], findings)
    return Checked({"sheets": [1, 1], "cells": [len(found), total], "pairs": pairs}, findings)
