"""The mapping record and the table record of one spreadsheet.

Each row of each sheet that holds anything is one row of the record, with the id
`<document>@<version>#<sheet>.r<row>`, where the row number is the one the spreadsheet shows. A
row keeps every cell of its own under the name of its column, so a field and its mapping values
stand together. A value that a merged range gives to a row is in it too, and the row says from
which cell it comes. Nothing is cut short.

Every element ends in one state of the ledger: recorded, left out with a reason and an actor, or a
gap. Where code is unsure of a header row or of a row that may be a title, the element is a gap
that waits for the decision on a question (`sheets.questions`). The record is checked against a
second reading of its source (`sheets.check`) before the secrets are masked
(`hive.ingest.masking`). No secret reaches a row, a sheet, a note or an element.
"""
from __future__ import annotations

import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from openpyxl.utils.cell import get_column_letter

from hive.apispec import mask
from hive.ingest import masking
from hive.ingest.credentials import holds_credentials
from hive.ingest.document.text import collapse, slug
from hive.ingest.ladder import HEADER_ROW, TITLE_ROW
from hive.ingest.ledger import GAP, LEFT_OUT, MASKED, RECORDED, Entry, verify_elements
from hive.ingest.sheets import check, questions, read
from hive.ingest.sheets.guard import is_bulk_row_count
from hive.ingest.sheets.layout import (
    A_FIELD,
    FIELD,
    HEADER,
    MAPPING_HEADER,
    NO_HEADER,
    PREAMBLE,
    SECTION,
    Header,
    Judged,
    Layout,
    Row,
    doubted_header,
    layout,
)

MAPPING, TABLE = "mapping", "table"
# A mapping value that says there is no mapping. Its pair is counted, and counted as such.
NOT_APPLICABLE = frozenset({"na", "n/a", "n.a.", "n.a", "-", "not applicable"})
_RESERVED = re.compile(r"(?:left|gap|note|mask)-\d+|untitled")
_LETTERS = re.compile(r"[A-Z]{1,3}")
# How much of a sheet a question shows: rows around its own, and cells of each row.
_ROWS_BEFORE, _ROWS_AFTER, _CELLS, _CELL_CHARS = 3, 6, 24, 60

_NO_MAPPING = ("no sheet has a header row that names a field and a mapping column: no mapping "
               "pair is identified")
_NO_FIELD = "mapping values in a row that names no field: the pair is not identified"
_TITLE_DOUBT = ("it holds only a value in the field column, so it is a title or a field. It is "
                "read as a title until then")
_NOT_ASKED = "Its name or its rows read like they hold credentials, so no model is asked"


@dataclass
class Record:
    base: str
    kind: str
    sheets: list[dict[str, Any]] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    # What a workbook holds outside its cells and the record keeps: shape text, validations.
    notes: list[dict[str, Any]] = field(default_factory=list)
    elements: list[Entry] = field(default_factory=list)
    # {what: [found in the record, counted in the source]}
    checked: dict[str, list[int]] = field(default_factory=dict)
    counts: dict[str, int | bool] = field(default_factory=dict)
    # The questions that the record asks and no decision covers yet.
    questions: list[questions.Question] = field(default_factory=list)
    # {decision: the answer that the record was built with, None while it waits}
    decisions: dict[str, str | None] = field(default_factory=dict)


@dataclass
class _Read:
    """One sheet as it was read: its layout and the rows of its record before masking."""

    sheet: read.Sheet
    taken: dict[check.Place, check.Place]
    cells: check.Cells
    layout: Layout
    # {row: {column: value}} of the formulas and the links, and {row: comments}
    formulas: dict[int, dict[int, str]]
    links: dict[int, dict[int, str]]
    comments: dict[int, list[read.Comment]]
    # (row, why) of the row that may name the columns, where code is unsure of it.
    doubt: tuple[int, str] | None
    judged: Judged


def _by_row(places: dict[check.Place, str]) -> dict[int, dict[int, str]]:
    rows: dict[int, dict[int, str]] = {}
    for (row, column), value in sorted(places.items()):
        rows.setdefault(row, {})[column] = value
    return rows


def _laid_out(number: int, sheet: read.Sheet, kind: str,
              verdicts: Mapping[questions.Place, questions.Verdict]) -> _Read:
    taken = check.inherited(sheet.cells, sheet.merges)
    cells = check.with_inherited(sheet.cells, taken)
    formulas, links = _by_row(sheet.formulas), _by_row(sheet.links)
    comments: dict[int, list[read.Comment]] = {}
    for comment in sheet.comments:
        comments.setdefault(comment.row, []).append(comment)
    # A row that holds only a comment, a link or a formula is a row too.
    for row in sorted({*formulas, *links, *comments}):
        cells.setdefault(row, {})
    own = {row: sheet.cells.get(row, {}) for row in cells}
    doubt = doubted_header(cells)
    asked = verdicts.get((HEADER_ROW, number, doubt[0])) if doubt else None
    judged = Judged(
        header=(doubt[0], asked.choice) if doubt and asked and asked.choice else None,
        fields=frozenset(row for (asks, sheet_number, row), verdict in verdicts.items()
                         if asks == TITLE_ROW and sheet_number == number
                         and verdict.choice == A_FIELD))
    found = layout(cells, mapping=kind == MAPPING, own=own, merges=sheet.merges, judged=judged)
    return _Read(sheet, taken, cells, found, formulas, links, comments, doubt, judged)


def _tables(number: int, held: _Read) -> Iterator[list[list[tuple[object, str]]]]:
    """The tables of a sheet that can mark a secret by their shape: each header with its rows,
    and each block of rows without an empty row between them."""
    def cells(row: int) -> dict[int, str]:
        return held.cells.get(row, {})

    labelled = {r for r, row in held.cells.items() if any(map(mask.names_secrets, row.values()))}

    def table(rows: Sequence[int]) -> list[list[tuple[object, str]]]:
        columns = sorted({c for r in rows for c in cells(r)})
        return [[((number, *held.taken.get((r, c), (r, c))), cells(r).get(c, ""))
                 for c in columns] for r in rows]

    under: dict[int, list[int]] = {header.row: [header.row] for header in held.layout.headers}
    for row in held.layout.rows:
        if row.header is not None and row.number != row.header.row:
            under[row.header.row].append(row.number)
    for rows in under.values():
        if labelled.intersection(rows):
            yield table(rows)
    block: list[int] = []
    for number_ in [*sorted(held.cells), None]:
        if block and (number_ is None or number_ != block[-1] + 1):
            start = next((i for i, r in enumerate(block) if len(cells(r)) > 1), None)
            if start is not None and labelled.intersection(block[start:]):
                plain = table(block[start:])
                yield plain
                # Read again below an empty row of column names, so that a label beside a value
                # counts in the first row too.
                yield [[((None,), "")] * len(plain[0]), *plain]
            block = []
        if number_ is not None:
            block.append(number_)


# What a workbook holds outside its cells and writes as a formula.
_FORMULA_EXTRAS = frozenset({"formula", "defined name"})


def _formulas(book: read.Book) -> Iterator[str]:
    for sheet in book.sheets:
        yield from sheet.formulas.values()
    for extra in book.extras:
        if extra.kind in _FORMULA_EXTRAS and extra.text:
            yield extra.text


def _texts(book: read.Book) -> Iterator[str]:
    for sheet in book.sheets:
        yield sheet.name
        for row in sheet.cells.values():
            yield from row.values()
        yield from sheet.formulas.values()
        yield from sheet.links.values()
        for comment in sheet.comments:
            yield comment.author
            yield comment.text
    for extra in book.extras:
        if extra.text:
            yield extra.text


class _Builder:
    def __init__(self, book: read.Book, base: str, kind: str,
                 verdicts: Mapping[questions.Place, questions.Verdict], closed: bool):
        self.book = book
        self.record = Record(base, kind)
        self.verdicts = verdicts
        # No model may see any row of the file.
        self.closed = closed
        # For each sheet, the rows that the record asks a judge about.
        self.asked: list[set[int]] = [set() for _ in book.sheets]
        self.header_waits = False
        self.waiting = 0
        self.read = [_laid_out(number, sheet, kind, verdicts)
                     for number, sheet in enumerate(book.sheets)]
        self.masking, self.marked = masking.workbook(
            (t for n, held in enumerate(self.read) for t in _tables(n, held)), _texts(book),
            _formulas(book))
        self._plain: dict[str, list[mask.Span]] = {}
        self._numbers: dict[str, int] = {}
        self.slugs: list[str] = []
        self.names: list[str] = []
        # For each sheet, the cells as the rows of the record write them, for the content check.
        # A cell that is masked stands there as it was read.
        self.written: list[check.Cells] = [{} for _ in self.read]

    # -- elements -------------------------------------------------------------------------------

    def _anchor(self, prefix: str) -> str:
        self._numbers[prefix] = self._numbers.get(prefix, 0) + 1
        return f"{prefix}-{self._numbers[prefix]}"

    def element(self, anchor: str, kind: str, state: str, **more: object) -> Entry:
        entry: Entry = {"id": f"{self.record.base}#{anchor}", "kind": kind, "state": state}
        entry.update({k: v for k, v in more.items() if v is not None})
        self.record.elements.append(entry)
        return entry

    def gap(self, kind: str, reason: str, **more: object) -> Entry:
        return self.element(self._anchor("gap"), kind, GAP, reason=reason, **more)

    # -- questions ------------------------------------------------------------------------------

    def _shown(self, number: int, row: int) -> dict[str, Any] | None:
        """A row as a question shows it, or None when no model may see it."""
        held = self.read[number]
        cells = {c: v for c, v in held.cells[row].items() if v.strip()}
        if self.closed or holds_credentials([held.sheet.name, *cells.values()]):
            return None
        return {"row": row, "cells": {
            get_column_letter(c): self.cell(number, held.taken.get((row, c), (row, c)))[0]
            [:_CELL_CHARS] for c in list(cells)[:_CELLS]}}

    def _state(self, number: int, row: int, header: int | None) -> dict[str, Any] | None:
        """What a judge is shown of a question about `row`."""
        asked = self._shown(number, row)
        if asked is None:
            return None
        held = self.read[number]
        filled = [n for n in sorted(held.cells) if any(map(str.strip, held.cells[n].values()))]
        at = filled.index(row)

        def around(rows: Sequence[int]) -> list[dict[str, Any]]:
            return [shown for n in rows if (shown := self._shown(number, n))]

        state: dict[str, Any] = {"sheet": self.names[number][:_CELL_CHARS], "row": asked,
                                 "rows_before": around(filled[max(0, at - _ROWS_BEFORE):at]),
                                 "rows_after": around(filled[at + 1:at + 1 + _ROWS_AFTER])}
        if header is not None and (shown := self._shown(number, header)):
            state["header"] = shown
        return state

    def question(self, kind: str, number: int, row: int, why: str,
                 header: int | None = None) -> questions.Verdict | None:
        """The verdict on a place where code is unsure. Without one, the place is listed as a gap
        that waits for its decision, or for a person when no model may see it."""
        self.asked[number].add(row)
        verdict = self.verdicts.get((kind, number, row))
        if verdict:
            self.record.decisions[verdict.decision] = verdict.choice
            if verdict.choice:
                return verdict
        place = {"sheet": self.slugs[number],
                 "row": f"{self.record.base}#{self.slugs[number]}.r{row}"}
        state = self._state(number, row, header)
        waits = "a decision"
        if state is None:
            waits, why = "a person", f"{why}. {_NOT_ASKED}"
        element = self.gap(kind, f"waits for {waits}: {why}", **place,
                           decision=verdict.decision if verdict else None)
        self.waiting += 1
        self.header_waits = self.header_waits or kind == HEADER_ROW
        if not verdict:
            self.record.questions.append(
                questions.Question(kind, number, row, why, state, element))
        return None

    # -- secrets --------------------------------------------------------------------------------

    def listed(self, spans: Sequence[mask.Span], location: str, where: str) -> None:
        """A `left out` entry for each secret that was masked at `location`."""
        for span in spans:
            self.element(self._anchor("mask"), MASKED, LEFT_OUT, location=location, field=where,
                         label=span.label, detector=span.detector, actor="code",
                         reason=f"a secret value is masked: {span.detector}")

    def spans(self, text: str, here: Sequence[mask.Span] = ()) -> list[mask.Span]:
        if here:
            return self.masking.spans(text, here=here)
        found = self._plain.get(text)
        if found is None:
            found = self._plain[text] = self.masking.spans(text)
        return found

    def masked(self, text: str, location: str, where: str, formula: bool = False) -> str:
        found = self.masking.formula_spans(text) if formula else self.spans(text)
        self.listed(found, location, where)
        return self.masking.apply(text, found)

    def cell(self, number: int, place: check.Place) -> tuple[str, list[mask.Span]]:
        """A cell as the record holds it, and what was masked in it."""
        text = self.read[number].sheet.cells[place[0]][place[1]]
        found = self.spans(text, here=self.marked.get((number, *place), ()))
        return self.masking.apply(text, found), found

    # -- sheets ---------------------------------------------------------------------------------

    def _identify(self) -> None:
        """The name of each sheet, and an id that comes from it."""
        used: set[str] = set()
        for number, held in enumerate(self.read, 1):
            location = f"{self.record.base}#sheet-{number}"
            name = self.masked(held.sheet.name, location, "sheet name")
            made = slug(name.replace(mask.MASK, "masked"))
            if _RESERVED.fullmatch(made):
                made = f"sheet-{number}"
            unique, again = made, 2
            while unique in used:
                unique, again = f"{made}-{again}", again + 1
            used.add(unique)
            # The masks of the name are listed under the id that the sheet gets.
            for entry in self.record.elements:
                if entry.get("location") == location:
                    entry["location"] = f"{self.record.base}#{unique}"
            self.slugs.append(unique)
            self.names.append(name)

    def _labels(self, number: int, header: Header) -> dict[int, str]:
        """{column: the label of its values}: the name that the header gives it, and the letter
        of the column where that name is not its own."""
        labels: dict[int, str] = {}
        taken: set[str] = set()
        for column, written in header.columns.items():
            source = self.read[number]
            if column in source.cells.get(header.row, {}):
                place = source.taken.get((header.row, column), (header.row, column))
                written = self.cell(number, place)[0]
            else:  # the name of a range that is merged across columns
                found = self.spans(written)
                written = self.masking.apply(written, found)
            label = collapse(written) or get_column_letter(column)
            # No two columns share a label, or one cell would take the place of another.
            while label in taken or _LETTERS.fullmatch(label):
                label = f"{label} ({get_column_letter(column)})"
            taken.add(label)
            labels[column] = label
        return labels

    def _row(self, number: int, row: Row, labels: dict[int, str]) -> dict[str, Any]:
        held = self.read[number]
        sheet = held.sheet
        anchor = f"{self.slugs[number]}.r{row.number}"
        name = f"{self.record.base}#{anchor}"
        element = self.element(anchor, "row", RECORDED, sheet=self.slugs[number])
        if row.why:
            element.update(actor="code", reason=f"read as a title: {row.why}")
        if row.doubt and row.header is not None:
            verdict = self.question(TITLE_ROW, number, row.number, _TITLE_DOUBT, row.header.row)
            if verdict:
                element.update(actor=verdict.actor, decision=verdict.decision,
                               reason=f"read as a {verdict.choice}: {verdict.actor} says so")

        # A header row and what stands above it name no column of their own.
        def label(column: int) -> str:
            named = None if row.kind in (HEADER, PREAMBLE) else labels.get(column)
            return named or get_column_letter(column)

        values: dict[str, str] = {}
        extra: dict[str, dict[str, str]] = {
            "merged": {}, "formulas": {}, "formats": {}, "stored": {}, "links": {}}
        cells = held.cells[row.number]
        masked: set[int] = set()
        for column in cells:
            place = held.taken.get((row.number, column), (row.number, column))
            values[label(column)], found = self.cell(number, place)
            if found:
                masked.add(column)
            if place != (row.number, column):
                extra["merged"][label(column)] = read.reference(*place)
                continue
            self.listed(found, name, label(column))
            if place in sheet.formats:
                extra["formats"][label(column)] = sheet.formats[place]
            if place in sheet.raw and not found:
                extra["stored"][label(column)] = sheet.raw[place]
        for what, places in (("formulas", held.formulas), ("links", held.links)):
            for column, value in places.get(row.number, {}).items():
                extra[what][label(column)] = self.masked(
                    value, name, label(column), formula=what == "formulas")
        differ = {c: values[label(c)] for c in cells
                  if c not in masked and values[label(c)] != cells[c]}
        self.written[number][row.number] = {**cells, **differ} if differ else cells
        out: dict[str, Any] = {"id": name, "sheet": self.names[number], "row": row.number,
                               "kind": row.kind}
        if row.section is not None:
            column = next(c for c, v in sheet.cells[row.section].items() if v.strip())
            out["section"] = self.cell(number, (row.section, column))[0]
        if row.kind == FIELD and row.header is not None:
            key = row.header.key
            if key is not None and cells.get(key, "").strip():
                out["field"] = values[label(key)]
            out["mapping"] = [label(c) for c in row.header.mapping if cells.get(c, "").strip()]
        out["fields"] = values
        out.update({k: v for k, v in extra.items() if v})
        if row.number in held.comments:
            written = []
            for comment in held.comments[row.number]:
                column_ = label(comment.column)
                text = self.masked(comment.text, name, f"comment of {column_}")
                author = self.masked(comment.author, name, f"comment author of {column_}")
                written.append({"column": column_, "author": author, "text": text})
                self.element(self._anchor("note"), "comment", RECORDED, row=name, text=text)
            out["comments"] = written
        if row.number in sheet.hidden_rows:
            out["hidden"] = True
        hidden = [label(c) for c in cells
                  if any(first <= c <= last for first, last in sheet.hidden_columns)]
        if hidden:
            out["hidden_columns"] = hidden
        return out

    def _sheet(self, number: int) -> None:
        held = self.read[number]
        sheet, made = held.sheet, self.slugs[number]
        mapping = self.record.kind == MAPPING
        element = self.element(made, "sheet", RECORDED, text=self.names[number],
                               hidden=True if sheet.state != "visible" else None)
        headers = held.layout.headers
        labels = {header.row: self._labels(number, header) for header in headers}
        first = len(self.record.rows)
        if held.doubt:
            self._header_question(number, *held.doubt)
        field_rows = pairs = not_applicable = 0
        for row in held.layout.rows:
            header = row.header
            out = self._row(number, row, labels[header.row] if header else {})
            self.record.rows.append(out)
            if not mapping or row.kind != FIELD or header is None:
                continue
            field_rows += 1
            cells = held.cells[row.number]
            values = [cells[c] for c in header.mapping if cells.get(c, "").strip()]
            if cells.get(header.key or 0, "").strip():
                pairs += len(values)
                not_applicable += sum(v.strip().casefold() in NOT_APPLICABLE for v in values)
            elif values:
                self.gap("pair", _NO_FIELD, sheet=made, row=out["id"])
        shown = []
        for header in headers:
            names = labels[header.row]
            entry: dict[str, Any] = {
                "row": header.row, "found_by": header.found_by,
                "columns": {get_column_letter(c): n for c, n in names.items()}}
            if header.key is not None:
                entry["key"] = names[header.key]
                entry["mapping"] = [names[c] for c in header.mapping]
            shown.append(entry)
        self.record.sheets.append({
            "id": made, "cite": element["id"], "name": self.names[number], "state": sheet.state,
            "rows": len(self.record.rows) - first,
            "cells": sum(len(row) for row in sheet.cells.values()),
            "field_rows": field_rows, "pairs": pairs, "pairs_not_applicable": not_applicable,
            "title_rows": sum(row.kind == SECTION for row in held.layout.rows),
            "merged_ranges": len(sheet.merges), "hidden_rows": len(sheet.hidden_rows),
            "hidden_columns": [f"{get_column_letter(a)}:{get_column_letter(b)}"
                               for a, b in sheet.hidden_columns],
            "headers": shown,
        })

    def _header_question(self, number: int, row: int, why: str) -> None:
        verdict = self.question(HEADER_ROW, number, row, why)
        if verdict is None:
            return
        made = self.slugs[number]
        said = {"sheet": made, "row": f"{self.record.base}#{made}.r{row}",
                "actor": verdict.actor, "decision": verdict.decision}
        mapping = self.record.kind == MAPPING
        header = next((h for h in self.read[number].layout.headers if h.row == row), None)
        if mapping and verdict.choice == NO_HEADER:
            self.gap(HEADER_ROW, f"{verdict.actor} says that row {row} names no columns: no "
                                 "mapping pair of this sheet is identified", **said)
        elif verdict.choice == MAPPING_HEADER and (header is None or header.key is None):
            self.gap(HEADER_ROW, f"{verdict.actor} reads row {row} as the header of a mapping, "
                                 "but code finds no mapping column in it", **said)
        else:
            self.element(f"{made}.header", HEADER_ROW, RECORDED, **said,
                         reason=questions.OPTIONS[str(verdict.choice)])

    def _extras(self) -> None:
        for extra in self.book.extras:
            made = None if extra.sheet is None else self.slugs[extra.sheet]
            anchor = self._anchor(
                {RECORDED: "note", LEFT_OUT: "left", GAP: "gap"}[extra.state])
            name = f"{self.record.base}#{anchor}"
            text = None if extra.text is None else self.masked(
                extra.text, name, "text", formula=extra.kind in _FORMULA_EXTRAS)
            self.element(anchor, extra.kind, extra.state, sheet=made, ref=extra.ref, text=text,
                         sha256=extra.sha256, reason=extra.reason or None,
                         actor="code" if extra.state == LEFT_OUT else None)
            if extra.state == RECORDED:
                note = {"id": name, "kind": extra.kind, "sheet": made, "ref": extra.ref,
                        "text": text}
                self.record.notes.append({k: v for k, v in note.items() if v is not None})

    def _check(self, data: bytes, fmt: str) -> None:
        compare = check.check_delimited if fmt == "csv" else check.check_xlsx
        stated = [check.Stated(
            held.layout.headers,
            self.asked[number] | {r.number for r in held.layout.rows if r.kind == FIELD},
            held.judged) for number, held in enumerate(self.read)]
        found = compare(data, self.book, self.written, self.record.kind == MAPPING, stated)
        self.record.checked = found.counts
        for finding in found.findings:
            made = None if finding.sheet is None else self.slugs[finding.sheet]
            ref = row = None
            if finding.row is not None and finding.column is not None:
                ref = read.reference(finding.row, finding.column)
                row = f"{self.record.base}#{made}.r{finding.row}"
            self.gap(finding.kind, finding.reason, sheet=made, ref=ref, row=row)

    def build(self, data: bytes, fmt: str) -> Record:
        self._identify()
        for number in range(len(self.read)):
            self._sheet(number)
        self._extras()
        if self.record.kind == MAPPING and not self.header_waits and not any(
                h.mapping for held in self.read for h in held.layout.headers):
            self.gap("header", _NO_MAPPING)
        self._check(data, fmt)
        sheets = self.record.sheets
        row_count = len(self.record.rows)
        counts: dict[str, int | bool] = {
            "sheets": len(sheets), "rows": row_count,
            "cells": sum(s["cells"] for s in sheets),
            **{k: sum(s[k] for s in sheets)
               for k in ("field_rows", "pairs", "pairs_not_applicable", "title_rows")},
            "open_questions": self.waiting}
        if self.record.kind == TABLE:
            counts["bulk"] = is_bulk_row_count(row_count)
        self.record.counts = counts
        verify_elements(self.record.elements)
        return self.record


def build(data: bytes, fmt: str, base: str, kind: str,
          verdicts: Mapping[questions.Place, questions.Verdict] | None = None,
          closed: bool = False) -> Record:
    """The record of kind `kind` (`mapping` or `table`) of a spreadsheet of format `fmt`
    (`xlsx` or `csv`). `base` starts every id. `verdicts` holds the decisions on the questions
    about the file, and `closed` says that no model may see its rows. Raises `read.SheetError`
    when the file cannot be read whole."""
    book = read.read_delimited(data) if fmt == "csv" else read.read_xlsx(data)
    return _Builder(book, base, kind, verdicts or {}, closed).build(data, fmt)
