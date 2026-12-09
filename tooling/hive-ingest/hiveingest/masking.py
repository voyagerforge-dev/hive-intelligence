"""Secrets leave the text of a file before a record, a judge or a reply holds it.

The rules for a string and for a table are those of `hiveapispec.mask`, which API records share.
This module applies them to what hive-ingest reads: a DoclingDocument and the count of its source,
a workbook that becomes a mapping record or a table record, what the diagram run reads in drawings
and pictures, the excerpt that the escalation ladder shows a judge, and the message of a failure.

A value that one place marks as a secret is also masked where it stands bare: a token anywhere in
the record, and any value in a short quote of the source, such as a gap.

A text of a Word file may carry the marks of tracked changes (`document.tracked`). The rules never
read the marks. They read the text with every change accepted, the original text, and the text with
every character, and each secret of any of the three is masked. The marks stay, so each part of a
value that they split is masked inside its own marks.
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import Any

from hiveapispec import mask

from hiveingest.document.probe import Probe
from hiveingest.document.text import collapse, squash
from hiveingest.document.tracked import Tracked
from hiveingest.excerpt import Sheet

# Members of a DoclingDocument that name a place or a kind, never content.
_NAMES = frozenset({"self_ref", "$ref", "cref", "label", "mimetype", "schema_name", "version",
                    "content_layer"})

# Members of what the diagram run reads that hold text. `rows` holds the rows of a table, and
# `ocr_tables` holds the cell grids that Docling OCR read in a picture.
_TEXTS = frozenset({"name", "title", "label", "labels", "detail", "text", "alt", "context",
                    "found", "section", "caption", "reason", "ocr", "ocr_forms"})

# (row, column, spans) of a table, both counted from 0.
Marks = list[tuple[int, int, list[mask.Span]]]

# Stands between a removed and an inserted text, which no version holds as one word.
_APART = -1

# A quoted sheet name of a formula, or a string of it, whose content is the group.
_QUOTED = re.compile(r"'(?:[^']|'')*'|\"((?:[^\"]|\"\")*)\"")


@dataclass(frozen=True)
class _Reading:
    """One reading of a text. `at` is the place in that text of each character, or `_APART`."""

    text: str
    at: Sequence[int]

    def placed(self, spans: Iterable[mask.Span]) -> Iterator[mask.Span]:
        """Spans of this reading, as spans of the text that it reads."""
        for span in spans:
            places = [at for at in self.at[span.start:span.end] if at != _APART]
            if places:
                yield mask.Span(places[0], places[-1] + 1, span.label, span.detector)


def _strings_joined(formula: str) -> _Reading:
    """The strings of a formula as one text, as `&` or CONCATENATE joins them, so that a label in
    one of them marks the value in the next."""
    places: list[int] = []
    for match in _QUOTED.finditer(formula):
        if match.group(1) is None:
            continue
        at, end = match.span(1)
        while at < end:
            places.append(at)
            at += 2 if formula[at] == '"' else 1  # a quote mark is written twice
    return _Reading("".join(formula[at] for at in places), places)


def _union(spans: Iterable[mask.Span]) -> list[mask.Span]:
    """Spans that overlap become one, with the label of the one that comes first in `spans`."""
    kept: list[tuple[int, mask.Span]] = []
    for rank, span in enumerate(spans):
        over = [held for held in kept if held[1].start < span.end and span.start < held[1].end]
        if over:
            kept = [held for held in kept if held not in over]
            rank, first = min(over, key=lambda held: held[0])
            every = [span, *(held[1] for held in over)]
            span = mask.Span(min(s.start for s in every), max(s.end for s in every),
                             first.label, first.detector)
        kept.append((rank, span))
    return sorted((span for _, span in kept), key=lambda s: s.start)


def _squeezed(text: str) -> tuple[str, list[int]]:
    """(the text without white space and invisible characters, the place of each character)."""
    places = [at for at, char in enumerate(text) if squash(char)]
    return "".join(text[at] for at in places), places


def _loose(source: Probe) -> tuple[str, ...]:
    """The texts of a count of a source beside its paragraphs and tables."""
    return (*(text for _, text in source.margins), *source.placeholders,
            *(note.text for note in source.notes or ()))


def _after_label(label: str, value: str) -> list[mask.Span]:
    """The secrets of `value` that the label on the line before it marks."""
    if not label.rstrip().endswith(":"):
        return []
    at = len(label) + 1
    return [mask.Span(s.start - at, s.end - at, s.label, s.detector)
            for s in mask.find(f"{label}\n{value}") if s.start >= at]


def _grid_of(table: dict) -> list[list[str]]:
    return [[str(cell.get("text", "")) for cell in row]
            for row in (table.get("data") or {}).get("grid", [])]


def _strings(node: Any) -> Iterator[str]:
    pending = [node]
    while pending:
        value = pending.pop()
        if isinstance(value, str):
            if not value.startswith("data:"):
                yield value
        elif isinstance(value, dict):
            pending.extend(v for k, v in reversed(value.items()) if k not in _NAMES)
        elif isinstance(value, list):
            pending.extend(reversed(value))


class Masking:
    """The masks of one document. It learns every secret first, so that a copy that comes before
    the place that marks it is masked too.

    Every span that it returns is a span of the text as given, marks of tracked changes included.
    """

    def __init__(self, document: dict | None = None, source: Probe | None = None,
                 tracked: Tracked | None = None):
        self.tracked = tracked or Tracked()
        self.copies = mask.Copies(mask.TEXT)
        # {text, white space collapsed: (value, label, detector) that its surroundings mark}
        self._marked: dict[str, list[tuple[str, str, str]]] = {}
        # {number of a change: (a part of it, (start, end, label, detector) of the secrets there)}
        self._parts: dict[int, dict[tuple[str, tuple[tuple[int, int, str, str], ...]], None]] = {}
        texts: list[str] = []
        grids: list[list[list[str]]] = []
        if document is not None:
            self._learn_texts([str(t.get("text", "")) for t in document.get("texts", [])])
            held = [_grid_of(table) for table in document.get("tables", [])]
            for grid in held:
                self._learn_grid(grid)
            for text in _strings(document):
                self._learn(text)
            texts.extend(_strings(document))
            grids.extend(held)
        if source is not None:
            self._learn_source(source)
        marked = self.tracked.source
        if marked is not None:
            self._learn_source(marked)
            for text in self.tracked.comments:
                self._learn(text)
            texts.extend((*(marked.paragraphs or ()), *_loose(marked), *self.tracked.comments))
            grids.extend([list(row) for row in rows] for rows in marked.tables or ())
        if self.tracked.changes:
            self._place_in_changes(texts, grids)

    # -- readings of a text with tracked changes -------------------------------------------------

    def _characters(self, text: str) -> list[tuple[int, int | None]] | None:
        """(place, number of the change or None) of each character that is no mark, or None for
        a text without marks."""
        if not self.tracked.changes:
            return None
        segments = self.tracked.segments(text)
        if sum(len(part) for _, part in segments) == len(text):
            return None
        found, at = [], 0
        for number, part in segments:
            for char in part:
                at = text.index(char, at)
                found.append((at, number))
                at += 1
        return found

    def _readings(self, text: str) -> list[_Reading]:
        """The text itself. In a file with tracked changes: the text with every change accepted,
        the original text, and the text with every character."""
        if not self.tracked.changes:
            return [_Reading(text, range(len(text)))]
        characters = self._characters(text) or [(at, None) for at in range(len(text))]
        removed = {n for n, change in enumerate(self.tracked.changes) if change.removed}
        accepted = [at for at, number in characters if number not in removed]
        original = [at for at, number in characters if number is None or number in removed]
        every: list[int] = []
        before: int | None = None
        for at, number in characters:
            if (number is not None and before is not None
                    and (number in removed) != (before in removed)):
                every.append(_APART)
            every.append(at)
            before = number
        return [_Reading("".join(" " if at == _APART else text[at] for at in places), places)
                for places in (accepted, original, every)]

    def _versions(
        self, rows: Sequence[Sequence[str]],
    ) -> Iterator[list[list[tuple[tuple[int, int], _Reading]]]]:
        """Each reading of a table, as ((row, column), reading of that cell), without the rows
        and columns that the version does not have."""
        cells = [[self._readings(cell) for cell in row] for row in rows]
        width = max(map(len, rows), default=0)
        for kind in range(3 if self.tracked.changes else 1):
            def gone(places: Sequence[tuple[int, int]], kind: int = kind) -> bool:
                return (any(rows[r][c].strip() for r, c in places)
                        and not any(cells[r][c][kind].text.strip() for r, c in places))

            kept = [r for r, row in enumerate(rows) if not gone([(r, c) for c in range(len(row))])]
            columns = [c for c in range(width)
                       if not gone([(r, c) for r in kept if c < len(rows[r])])]
            yield [[((r, c), cells[r][c][kind]) for c in columns if c < len(rows[r])]
                   for r in kept]

    def _shape(self, rows: Sequence[Sequence[str]]) -> dict[tuple[int, int], list[mask.Span]]:
        """What the shape of a table marks, in any of its versions."""
        if all(self._characters(cell) is None for row in rows for cell in row):
            return mask.grid(rows)
        found: dict[tuple[int, int], list[mask.Span]] = {}
        for version in self._versions(rows):
            texts = [[reading.text for _, reading in row] for row in version]
            for (row, column), spans in mask.grid(texts).items():
                place, reading = version[row][column]
                found.setdefault(place, []).extend(reading.placed(spans))
        return {place: _union(spans) for place, spans in found.items()}

    # -- learning --------------------------------------------------------------------------------

    def _learn(self, text: str) -> None:
        for reading in self._readings(text):
            self.copies.learn_spans(reading.text, mask.find(reading.text))

    def _learn_source(self, source: Probe) -> None:
        self._learn_texts(list(source.paragraphs or ()))
        for rows in source.tables or ():
            self._learn_grid([list(row) for row in rows])
        for text in _loose(source):
            self._learn(text)

    def _learn_texts(self, texts: Sequence[str]) -> None:
        """Texts in reading order, so that a label on one line marks the value on the next."""
        for text in texts:
            self._learn(text)
        for version in zip(*map(self._readings, texts), strict=True):
            # A line that this version does not have stands between no label and its value.
            held = [reading.text for text, reading in zip(texts, version, strict=True)
                    if reading.text.strip() or not text.strip()]
            for label, value in pairwise(held):
                for span in _after_label(label, value):
                    found = value[span.start:span.end]
                    self.copies.learn(found, span.label)
                    self._marked.setdefault(collapse(value), []).append(
                        (found, span.label, span.detector))

    def _learn_grid(self, rows: Sequence[Sequence[str]]) -> None:
        for version in self._versions(rows):
            texts = [[reading.text for _, reading in row] for row in version]
            for (row, column), spans in mask.grid(texts).items():
                self.copies.learn_spans(texts[row][column], spans)

    def _place_in_changes(self, texts: Sequence[str],
                          grids: Sequence[Sequence[Sequence[str]]]) -> None:
        """Note which parts of which change hold a secret, wherever the change stands."""
        for text in texts:
            self._note(text, self.spans(text))
        for rows in grids:
            shaped = self._shape(rows)
            for row, cells in enumerate(rows):
                for column, cell in enumerate(cells):
                    self._note(cell, self.spans(cell, here=shaped.get((row, column), [])))

    def _note(self, text: str, spans: Sequence[mask.Span]) -> None:
        characters = self._characters(text)
        if characters is None or not spans:
            return
        done = 0
        for number, part in self.tracked.segments(text):
            places = [at for at, _ in characters[done:done + len(part)]]
            done += len(part)
            if number is None:
                continue
            covered = []
            for span in spans:
                inside = [n for n, at in enumerate(places) if span.start <= at < span.end]
                if inside:
                    covered.append((inside[0], inside[-1] + 1, span.label, span.detector))
            if covered:
                self._parts.setdefault(number, {})[part, tuple(covered)] = None

    # -- masking ---------------------------------------------------------------------------------

    def _read(self, text: str, quote: bool, here: Sequence[mask.Span] = ()) -> list[mask.Span]:
        """The secrets of a text without marks."""
        found = mask.join(mask.find(text), list(here))
        marked = []
        for value, label, detector in self._marked.get(collapse(text), []):
            at = text.find(value)
            if at >= 0:
                marked.append(mask.Span(at, at + len(value), label, detector))
        return mask.join(mask.join(found, marked), self.copies.find(text, every=quote))

    def spans(self, text: str, quote: bool = False,
              here: Sequence[mask.Span] = ()) -> list[mask.Span]:
        """The secrets of a text. `here` is what its place in a table marks. `quote`: a short
        quote of the source, which loses every value that is a secret somewhere, also a plain
        word."""
        if self._characters(text) is None:
            return self._read(text, quote, here)
        found = list(here)
        for reading in self._readings(text):
            found.extend(reading.placed(self._read(reading.text, quote)))
        return _union(found)

    def formula_spans(self, formula: str) -> list[mask.Span]:
        """The secrets of a formula: of its text as written, and of its strings joined. It is a
        short quote of the source."""
        joined = _strings_joined(formula)
        return _union([*self.spans(formula, quote=True),
                       *joined.placed(self.spans(joined.text, quote=True))])

    def change_spans(self, number: int, text: str) -> list[mask.Span]:
        """The secrets of `text`, the whole of a change as the source reads: those that it shows
        by itself, and those that cover a part of it where it stands. A value that the marks
        split is found only there. If a part cannot be placed in `text`, all of it goes."""
        squeezed, at = _squeezed(text)
        found: list[mask.Span] = []
        for part, covered in self._parts.get(number, {}):
            held, places = _squeezed(part)
            for start, end, label, detector in covered:
                inside = [n for n, place in enumerate(places) if start <= place < end]
                if not inside:
                    continue
                starts = [m.start() for m in re.finditer(f"(?={re.escape(held)})", squeezed)]
                if not starts:
                    return [mask.Span(0, len(text), label, detector)]
                found.extend(mask.Span(at[s + inside[0]], at[s + inside[-1]] + 1, label, detector)
                             for s in starts)
        return _union([*found, *self.spans(text, quote=True)])

    def value(self, text: str, span: mask.Span) -> str:
        """The characters of a span, without the marks that it holds."""
        held = text[span.start:span.end]
        if not self.tracked.changes:
            return held
        return "".join(part for _, part in self.tracked.segments(held))

    def apply(self, text: str, spans: Sequence[mask.Span]) -> str:
        """`text` with `MASK` in place of each span. The marks of tracked changes stay."""
        characters = self._characters(text)
        if characters is None:
            return mask.apply(text, spans)
        content = {at for at, _ in characters}
        runs: list[mask.Span] = []
        for span in spans:
            start = None
            for at in range(span.start, span.end + 1):
                inside = at < span.end and at in content
                if inside and start is None:
                    start = at
                elif not inside and start is not None:
                    runs.append(mask.Span(start, at, span.label, span.detector))
                    start = None
        return mask.apply(text, runs)

    def text(self, text: str) -> str:
        return self.apply(text, self.spans(text))

    def grid(self, rows: Sequence[Sequence[str]]) -> tuple[list[list[str]], Marks]:
        """A table without its secrets, and where they stood."""
        shaped = self._shape(rows)
        masked: list[list[str]] = []
        marks: Marks = []
        for number, row in enumerate(rows):
            cells = []
            for column, cell in enumerate(row):
                spans = self.spans(cell, here=shaped.get((number, column), []))
                if spans:
                    marks.append((number, column, spans))
                cells.append(self.apply(cell, spans))
            masked.append(cells)
        return masked, marks

    def document(self, document: dict) -> tuple[dict, list[tuple[str, str, mask.Span]]]:
        """(the DoclingDocument without its secrets, (pointer, value, span) of each mask).
        A part without a secret is returned as it is."""
        found: list[tuple[str, str, mask.Span]] = []

        def string(text: str, pointer: str, spans: list[mask.Span]) -> str:
            found.extend((pointer, self.value(text, s), s) for s in spans)
            return self.apply(text, spans) if spans else text

        def walk(node: Any, pointer: str) -> Any:
            if isinstance(node, str):
                return node if node.startswith("data:") else string(node, pointer, self.spans(node))
            if isinstance(node, list):
                return [walk(v, f"{pointer}/{n}") for n, v in enumerate(node)]
            if not isinstance(node, dict):
                return node
            return {k: v if k in _NAMES else walk(v, f"{pointer}/{k}") for k, v in node.items()}

        def table(node: dict, pointer: str) -> dict:
            """A table, whose cells Docling holds twice: in the grid and in a list."""
            data = node.get("data") or {}
            grid = _grid_of(node)
            shaped = self._shape(grid)

            def cell(held: dict, at: str, place: tuple[object, object]) -> dict:
                out = walk({k: v for k, v in held.items() if k != "text"}, at)
                if "text" in held:
                    text = str(held["text"])
                    row, column = place
                    here: list[mask.Span] = []
                    if (isinstance(row, int) and isinstance(column, int) and row < len(grid)
                            and column < len(grid[row]) and grid[row][column] == text):
                        here = shaped.get((row, column), [])
                    spans = self.spans(text, here=here)
                    out["text"] = string(text, f"{at}/text", spans)
                return {k: out[k] for k in held}

            out = walk({k: v for k, v in node.items() if k != "data"}, pointer)
            held = walk({k: v for k, v in data.items() if k not in ("grid", "table_cells")},
                        f"{pointer}/data")
            if "grid" in data:
                held["grid"] = [
                    [cell(c, f"{pointer}/data/grid/{r}/{n}", (r, n)) for n, c in enumerate(row)]
                    for r, row in enumerate(data["grid"])]
            if "table_cells" in data:
                held["table_cells"] = [
                    cell(c, f"{pointer}/data/table_cells/{n}",
                         (c.get("start_row_offset_idx"), c.get("start_col_offset_idx")))
                    for n, c in enumerate(data["table_cells"])]
            if "data" in node:
                out["data"] = {k: held[k] for k in data}
            return {k: out[k] for k in node}

        out = {}
        for key, value in document.items():
            if key == "tables":
                out[key] = [table(t, f"tables/{n}") for n, t in enumerate(value)]
            else:
                out[key] = value if key in _NAMES else walk(value, key)
        return out, found


def message(text: object) -> str:
    """A reason or a message of a failure, which may quote a file."""
    held = str(text)
    return mask.apply(held, mask.find(held))


def _span_size(cell: Mapping[str, Any], key: str) -> int:
    value = cell.get(key, 1)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 1


def _cell_place(cell: Mapping[str, Any]) -> tuple[int, int] | None:
    row, col = cell.get("row"), cell.get("col")
    if (isinstance(row, int) and not isinstance(row, bool)
            and isinstance(col, int) and not isinstance(col, bool)
            and row >= 0 and col >= 0):
        return row, col
    return None


def _cell_grid(table: Mapping[str, Any]) -> list[list[str]]:
    """The cell texts of an OCR table as a 2D grid, for `mask.grid`."""
    placed = [(place, cell) for cell in table.get("cells") or []
              if isinstance(cell, Mapping) and (place := _cell_place(cell)) is not None]
    if not placed:
        return []
    height = max(row + _span_size(cell, "row_span") for (row, _), cell in placed)
    width = max(col + _span_size(cell, "col_span") for (_, col), cell in placed)
    grid = [[""] * width for _ in range(height)]
    for (row, col), cell in placed:
        text = str(cell.get("text", ""))
        for r in range(row, row + _span_size(cell, "row_span")):
            for c in range(col, col + _span_size(cell, "col_span")):
                grid[r][c] = text
    return grid


def reading(held: dict, source: Probe | None = None) -> tuple[dict, list[tuple[str, mask.Span]]]:
    """What the diagram run read in a file or a picture, without its secrets, and
    (pointer, span) of each mask. `source` is the count of the file, whose tables mark values too.
    The text of an element is a short quote of the source."""
    masking = Masking(source=source)
    texts: list[str] = []
    found: list[tuple[str, mask.Span]] = []

    def learn(node: Any, key: str) -> None:
        if key == "rows":
            masking._learn_grid(node)
            texts.extend(cell for row in node for cell in row)
        elif key == "ocr_tables":
            for table in node:
                if not isinstance(table, Mapping):
                    continue
                grid = _cell_grid(table)
                if grid:
                    masking._learn_grid(grid)
                for cell in table.get("cells") or []:
                    if (isinstance(cell, Mapping) and isinstance(cell.get("text"), str)
                            and cell["text"]):
                        texts.append(cell["text"])
        elif isinstance(node, dict):
            for name, value in node.items():
                learn(value, name)
        elif isinstance(node, list):
            for value in node:
                learn(value, key)
        elif isinstance(node, str) and key in _TEXTS:
            texts.append(node)

    def ocr_table(table: Mapping[str, Any], pointer: str, quote: bool) -> dict[str, Any]:
        grid = _cell_grid(table)
        shaped = masking._shape(grid) if grid else {}
        cells: list[dict[str, Any]] = []
        for n, cell in enumerate(table.get("cells") or []):
            out = dict(cell)
            if isinstance(out.get("text"), str):
                text = out["text"]
                here: list[mask.Span] = []
                place = _cell_place(out)
                if place is not None:
                    row, col = place
                    here = _union(
                        span
                        for r in range(row, row + _span_size(out, "row_span"))
                        for c in range(col, col + _span_size(out, "col_span"))
                        for span in shaped.get((r, c), ())
                        if r < len(grid) and c < len(grid[r]) and grid[r][c] == text
                    )
                spans = masking.spans(text, quote, here=here)
                found.extend((f"{pointer}/cells/{n}/text", s) for s in spans)
                out["text"] = masking.apply(text, spans)
            cells.append(out)
        return {**table, "cells": cells}

    def walk(node: Any, key: str, pointer: str, quote: bool) -> Any:
        if key == "rows":
            rows, marks = masking.grid(node)
            found.extend((f"{pointer}/{r}/{c}", s) for r, c, spans in marks for s in spans)
            return rows
        if key == "ocr_tables":
            return [ocr_table(table, f"{pointer}/{n}", quote) for n, table in enumerate(node)]
        if isinstance(node, dict):
            return {name: walk(value, name, f"{pointer}/{name}".lstrip("/"), "state" in node)
                    for name, value in node.items()}
        if isinstance(node, list):
            return [walk(value, key, f"{pointer}/{n}", quote) for n, value in enumerate(node)]
        if not (isinstance(node, str) and key in _TEXTS):
            return node
        spans = masking.spans(node, quote)
        found.extend((pointer, s) for s in spans)
        return masking.apply(node, spans)

    learn(held, "")
    masking._learn_texts(texts)
    return walk(held, "", "", False), found


def sheets(read: Sequence[Sheet]) -> tuple[list[Sheet], list[tuple[str, mask.Span]]]:
    """The sheets of an excerpt without their secrets, and (location, span) of each mask."""
    masking = Masking()
    for sheet in read:
        masking._learn_grid(sheet.rows)
        for row in sheet.rows:
            for cell in row:
                masking.copies.learn_spans(cell, mask.find(cell))
    out: list[Sheet] = []
    found: list[tuple[str, mask.Span]] = []
    for number, sheet in enumerate(read, 1):
        rows, marks = masking.grid(sheet.rows)
        spans = masking.spans(sheet.name)
        found += [(f"sheet {number} name", s) for s in spans]
        found += [(f"sheet {number} row {r + 1} column {c + 1}", s)
                  for r, c, held in marks for s in held]
        out.append(Sheet(mask.apply(sheet.name, spans), rows))
    return out, found


def workbook(tables: Iterable[Sequence[Sequence[tuple[object, str]]]], texts: Iterable[str],
             formulas: Iterable[str]) -> tuple[Masking, dict[object, list[mask.Span]]]:
    """The masks of one workbook, and what the shape of its tables marks, by place.

    `tables` are its tables, each as rows of (place, text of the cell). One place may stand in
    several tables. Only a table with a cell that labels a secret (`mask.names_secrets`) can mark
    anything, so a caller may leave out the others. `texts` are all the texts of the workbook,
    and `formulas` those of them that are formulas. Every secret is learned before one is
    masked.
    """
    masking = Masking()
    joined = (_strings_joined(formula).text for formula in formulas)
    for text in dict.fromkeys((*texts, *joined)):
        masking.copies.learn_spans(text, mask.find(text))
    marked: dict[object, list[mask.Span]] = {}
    for table in tables:
        rows = [[text for _, text in row] for row in table]
        for (row, column), spans in mask.grid(rows).items():
            place = table[row][column][0]
            marked[place] = _union([*marked.get(place, []), *spans])
            masking.copies.learn_spans(rows[row][column], spans)
    return masking, marked


def lines(read: Sequence[str]) -> tuple[list[str], list[tuple[str, mask.Span]]]:
    """The lines of an excerpt without their secrets, and (location, span) of each mask."""
    masking = Masking()
    masking._learn_texts(read)
    out: list[str] = []
    found: list[tuple[str, mask.Span]] = []
    for number, line in enumerate(read, 1):
        spans = masking.spans(line)
        found += [(f"line {number}", s) for s in spans]
        out.append(mask.apply(line, spans))
    return out, found
