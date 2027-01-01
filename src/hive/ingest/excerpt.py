"""The start of a file, read locally: what code rules read, and what a judge may be shown.

Only the first rows of each sheet, or the first lines of a text, are read. Nothing here sends
anything.
"""
from __future__ import annotations

import codecs
import csv
import io
import json
import warnings
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import IO, Any

import msoffcrypto
import openpyxl

from hive.gen.systemone import json_bytes
from hive.ingest.detect import EXCEL_PASSWORD

SHEET_FORMATS = frozenset({"xlsx", "csv"})
LINE_FORMATS = frozenset({"text", "sql", "xml", "svg"})

# How much is read of each file.
READ_SHEETS, READ_ROWS, READ_COLUMNS, READ_LINES = 40, 40, 60, 40
# How much of that may leave the machine in one question.
STATE_BYTES = 12_000
_SHEETS, _ROWS, _CELLS, _CELL_CHARS, _LINE_CHARS = 8, 6, 24, 60, 200


@dataclass(frozen=True)
class Sheet:
    name: str
    rows: list[list[str]]


def _cells(row: tuple[object, ...] | list[str]) -> list[str]:
    """The cells of a row, each in its column, up to the last filled one."""
    cells = [" ".join(str(cell).split()) if cell is not None else "" for cell in row]
    while cells and not cells[-1]:
        cells.pop()
    return cells


def _workbook(stream: IO[bytes]) -> list[Sheet]:
    with warnings.catch_warnings():
        # openpyxl warns about print areas and extensions it skips. None of it matters here.
        warnings.simplefilter("ignore")
        book = openpyxl.load_workbook(stream, read_only=True, data_only=True)
        try:
            return [
                Sheet(sheet.title, [
                    cells for row in sheet.iter_rows(
                        max_row=READ_ROWS, max_col=READ_COLUMNS, values_only=True)
                    if (cells := _cells(row))
                ])
                for sheet in book.worksheets[:READ_SHEETS]
            ]
        finally:
            book.close()


def _text_encoding(path: Path) -> str:
    with path.open("rb") as handle:
        head = handle.read(64 * 1024)
    if head.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return "utf-16"
    try:
        codecs.getincrementaldecoder("utf-8-sig")().decode(head, final=False)
    except UnicodeDecodeError:
        return "cp1252"
    return "utf-8-sig"


def _csv(path: Path) -> list[Sheet]:
    with path.open(encoding=_text_encoding(path), errors="replace", newline="") as handle:
        sample = handle.read(8192)
        handle.seek(0)
        try:
            dialect: Any = csv.Sniffer().sniff(sample, delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        rows = [cells for row in islice(csv.reader(handle, dialect), READ_ROWS)
                if (cells := _cells(row))]
    return [Sheet("(csv)", rows)]


def read_sheets(path: Path, fmt: str, protected: bool) -> list[Sheet]:
    """The first rows of each sheet. `protected`: it opens with Excel's default password."""
    if fmt == "csv":
        return _csv(path)
    with path.open("rb") as handle:
        if not protected:
            return _workbook(handle)
        plain = io.BytesIO()
        office = msoffcrypto.OfficeFile(handle)
        office.load_key(password=EXCEL_PASSWORD)
        office.decrypt(plain)
        return _workbook(plain)


def read_lines(path: Path) -> list[str]:
    with path.open(encoding=_text_encoding(path), errors="replace") as handle:
        text = handle.read(64 * 1024)
    return [line.rstrip() for line in text.splitlines() if line.strip()][:READ_LINES]


def filled(row: list[str]) -> list[str]:
    return [cell for cell in row if cell]


def sheet_state(relative: str, fmt: str, sheets: list[Sheet]) -> dict[str, Any]:
    state: dict[str, Any] = {
        "path": relative,
        "format": fmt,
        "sheets": [sheet.name[:_CELL_CHARS] for sheet in sheets],
        "first_rows": [
            {"sheet": sheet.name[:_CELL_CHARS],
             "rows": [[cell[:_CELL_CHARS] for cell in filled(row)[:_CELLS]]
                      for row in sheet.rows[:_ROWS]]}
            for sheet in sheets[:_SHEETS]
        ],
    }
    return bounded(state, STATE_BYTES)


def line_state(relative: str, fmt: str, lines: list[str]) -> dict[str, Any]:
    state = {"path": relative, "format": fmt,
             "first_lines": [line[:_LINE_CHARS] for line in lines]}
    return bounded(state, STATE_BYTES)


def _lists(value: object) -> Iterator[list[Any]]:
    """Every list inside `value` that still has something to give up."""
    if isinstance(value, list) and len(value) > 1:
        yield value
    for child in value.values() if isinstance(value, dict) else value if isinstance(
            value, list) else ():
        yield from _lists(child)


def bounded(state: dict[str, Any], limit: int) -> dict[str, Any]:
    """A copy of `state` within `limit` bytes. The largest list loses its last item, again and
    again, so the first sheets, rows and cells stay."""
    state = json.loads(json.dumps(state))
    while json_bytes(state) > limit and (lists := list(_lists(state))):
        max(lists, key=json_bytes).pop()
    return state
