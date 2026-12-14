"""PaddleOCR-VL's `Table Recognition:` answer (OTSL) as a compact table grid.

OTSL writes a table row by row: `<fcel>` opens a cell with text, `<ecel>` an empty cell,
`<lcel>` continues the cell on the left, `<ucel>` the cell above, `<xcel>` both, and `<nl>`
ends a row. The grid is the compact shape of a Docling table's cells: `num_rows`,
`num_cols` and `cells` sorted by `(row, col)`, each cell keeping `row_span`, `col_span` and
`column_header` only when they differ from 1, 1 and false.
"""

from __future__ import annotations

import re
from typing import Any

_TAG = re.compile(r"(<fcel>|<ecel>|<lcel>|<ucel>|<xcel>|<nl>)")
_OPENS = ("<fcel>", "<ecel>")
_LEFT = ("<lcel>", "<xcel>")
_UP = ("<ucel>", "<xcel>")
_COLUMN_LETTER = re.compile(r"[A-Z]{1,2}")


def _rows(otsl: str) -> list[list[tuple[str, str]]]:
    rows: list[list[tuple[str, str]]] = []
    row: list[tuple[str, str]] = []
    for part in _TAG.split(otsl):
        if part == "<nl>":
            rows.append(row)
            row = []
        elif _TAG.fullmatch(part):
            row.append((part, ""))
        elif row:
            tag, text = row[-1]
            row[-1] = (tag, text + part)
    if row:
        rows.append(row)
    return [r for r in rows if r]


def parse(otsl: str) -> dict[str, Any] | None:
    """The grid the answer describes, or None when it holds no cell."""
    rows = _rows(otsl)
    if not rows:
        return None
    num_cols = max(len(r) for r in rows)

    def tag(r: int, c: int) -> str | None:
        return rows[r][c][0] if c < len(rows[r]) else None

    cells: list[dict[str, Any]] = []
    for r, row in enumerate(rows):
        for c, (kind, text) in enumerate(row):
            if kind not in _OPENS:
                continue
            col_span = 1
            while tag(r, c + col_span) in _LEFT:
                col_span += 1
            row_span = 1
            while r + row_span < len(rows) and tag(r + row_span, c) in _UP:
                row_span += 1
            cell: dict[str, Any] = {"row": r, "col": c}
            if row_span > 1:
                cell["row_span"] = row_span
            if col_span > 1:
                cell["col_span"] = col_span
            cell["text"] = text.strip() if kind == "<fcel>" else ""
            cells.append(cell)
    if not cells:
        return None
    cells.sort(key=lambda cell: (cell["row"], cell["col"]))
    table = {"num_rows": len(rows), "num_cols": num_cols, "cells": cells}
    infer_column_header(table)
    return table


def _banner(row_cells: list[dict[str, Any]]) -> bool:
    """A row above the real header: one cell or one text across the width (a title or a
    toolbar caption), or a spreadsheet's A, B, C column-letter bar."""
    texts = [cell["text"] for cell in row_cells if cell["text"]]
    if len(texts) <= 1:
        return True
    letters = [t for t in texts if _COLUMN_LETTER.fullmatch(t)]
    return len(letters) == len(texts) and texts == sorted(texts, key=lambda t: (len(t), t))


def infer_column_header(table: dict[str, Any]) -> None:
    """Flag the first row that is not a banner as the column header.

    OTSL has no header token, so without this every table's header is unknown; a reader
    that falls back to row 0 then offers a title or toolbar as the column names.
    """
    for row in range(table["num_rows"]):
        row_cells = [cell for cell in table["cells"] if cell["row"] == row]
        if not row_cells or _banner(row_cells):
            continue
        for cell in row_cells:
            # text moves after column_header, the key order of a compact Docling table
            # cell, so a picture's cells and a page's serialize alike.
            text = cell.pop("text")
            cell["column_header"] = True
            cell["text"] = text
        return
