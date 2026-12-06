"""Which row of a sheet names its columns, which columns hold mapping values, and what each row is.

Code reads the header row from the names that spreadsheets give their columns. A sheet may have its
header after a title, or after the first rows of its table, and it may hold several tables, each
with a header of its own. A header that code reads only from its shape names columns but never
makes a mapping pair.

Code is unsure of two places, and a judge may settle them (`Judged`): the row that may name the
columns of a sheet where code reads no names, and a row below a mapping header that holds only a
value in the field column. Until then the first stays as code reads it, and the second is read as
a title.

In a mapping sheet one column names the field: of the columns whose name says so, the one that the
table fills most, else the first named column. A column that describes the field (its type, length,
notes and the like) is an attribute. Every other named column holds mapping values. A pair is a
field with the value of one mapping column.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

HEADER, SECTION, FIELD, ROW, PREAMBLE = "header", "section", "field", "row", "preamble"
BY_NAMES, BY_SHAPE, BY_DECISION = "names", "shape", "decision"
# What a judge says of a row that may name the columns, and of a row that may be a title.
MAPPING_HEADER, PLAIN_HEADER, NO_HEADER = "mapping", "columns", "none"
A_TITLE, A_FIELD = "title", "field"

Cells = Mapping[int, Mapping[int, str]]

# How far down a sheet its first header row is looked for, in rows that hold something.
_SEARCHED = 40
_NAME_CHARS, _SHAPE_CHARS, _NAME_WORDS, _LONG_NAME_WORDS = 200, 60, 5, 16
# The fewest column names that make a row a header, and a later table's header without a gap.
_NAMES_OF_A_HEADER, _NAMES_OF_A_TABLE = 2, 3
# A sheet with this many rows of this many cells is a table that should name its columns.
_TABULAR_ROWS, _TABULAR_CELLS = 3, 3

_FIELD_NAMED = re.compile(
    r"(?:[\w/&.-]+ ){0,3}?(?:field|attribute|parameter|element|property)s?(?: ?name| path| id)?"
    r"(?: ?\([^)]*\))?|.*\bfield path\b.*")
_NOT_A_KEY = re.compile(r"mapp|destination|target")
_AUGMENT = re.compile(r"\baugment")
_MAPPED = re.compile(r"mapp|\bjson\b|(?:client|customer) values?|\btrigger\b")
_ATTRIBUTE = re.compile(
    r"\b(?:types?|descriptions?|required|mandatory|optional|length|size|read ?only|permitted|"
    r"default|schema|format|examples?|samples?|notes?|remarks?|comments?|validations?|status|"
    r"verified)\b|\b(?:min|max)(?:imum)?\.? ?length\b|\bto (?:be )?(?:confirm|verify)|"
    r"^(?:(?:s|sl|sr|page) ?\.? ?no|no|#)$")
# A column name that shows by itself that its sheet maps something.
_SIGNAL = re.compile(
    r"mapp|\bjson\b|(?:client|customer) values?|\btransformation\b|"
    r"\b(?:source|destination|target) (?:value|field|attribute|column|element)")
_GENERAL = re.compile(
    r"id|name|values?|steps?|actions?|expected(?: results?)?|actual results?|results?|owner|"
    r"date|due date|scenario(?: detail)?|priority|events?(?: name)?|"
    r"transaction(?: type)?|row count|code|user|user ?name|password|environment|url|host|title|"
    r"summary|category|conditions?|assignee|module|area|test (?:case|id|data)|count|total|quantity|"
    r"key|label")
_LONG_NAMED = re.compile(r"json mapping|mapping comment|(?:client|customer) mapp")
_NO_NAME = re.compile(r"[-+]?[\d.,:/ ]+%?|true|false")


@dataclass(frozen=True)
class Header:
    row: int
    found_by: str
    # {column: its name, as the header row writes it}
    columns: Mapping[int, str]
    # The column that names the field. Only in a header that makes pairs.
    key: int | None = None
    mapping: tuple[int, ...] = ()
    attributes: tuple[int, ...] = ()


@dataclass(frozen=True)
class Row:
    number: int
    kind: str
    # The header whose columns the row is read under.
    header: Header | None = None
    # The number of the section row that the row stands under.
    section: int | None = None
    # Why code is certain that a section row is a title.
    why: str | None = None
    # The row holds only a value in the field column, so code cannot tell a title from a field.
    doubt: bool = False


@dataclass(frozen=True)
class Judged:
    """What a judge said of the places of one sheet where code is unsure."""

    # (row, answer) on the row that may name the columns.
    header: tuple[int, str] | None = None
    # The rows that name a field although they hold nothing else.
    fields: frozenset[int] = frozenset()


UNJUDGED = Judged()


@dataclass(frozen=True)
class Layout:
    headers: tuple[Header, ...]
    rows: tuple[Row, ...]


def _plain(name: str) -> str:
    return " ".join(name.casefold().replace("_", " ").split()).strip(" *:?.")


def _filled(row: Mapping[int, str]) -> dict[int, str]:
    return {column: value for column, value in row.items() if value.strip()}


def _is_name(cell: str) -> bool:
    """Whether a cell reads like the name of a column."""
    name = _plain(cell)
    words = len(name.split())
    if _FIELD_NAMED.fullmatch(name) or _GENERAL.fullmatch(name):
        return words <= _NAME_WORDS
    if words <= _NAME_WORDS:
        return bool(_ATTRIBUTE.search(name) or _MAPPED.search(name) or _SIGNAL.search(name)
                    or _AUGMENT.search(name))
    return words <= _LONG_NAME_WORDS and bool(_LONG_NAMED.search(name))


def _may_name_columns(row: Mapping[int, str], limit: int = _NAME_CHARS) -> bool:
    return len(row) >= 2 and all(
        len(v) <= limit and not _NO_NAME.fullmatch(v.strip().casefold()) for v in row.values())


def _score(row: Mapping[int, str]) -> int:
    return sum(map(_is_name, row.values())) if _may_name_columns(row) else 0


def merged_across(merges: Sequence[tuple[int, int, int, int]], row: int, column: int) -> bool:
    """Whether the cell at this place is merged with cells to its right."""
    return any(top == row and left == column < right for top, left, _, right in merges)


def _first_header(filled: Sequence[tuple[int, dict[int, str]]]) -> tuple[int, str] | None:
    """(row number, how it was found) of the main header of a sheet."""
    searched = filled[:_SEARCHED]
    best = max(searched, key=lambda held: _score(held[1]), default=None)
    if best is not None and _score(best[1]) >= _NAMES_OF_A_HEADER:
        return best[0], BY_NAMES
    # No row names its columns in known words: the first row with several cells may still.
    for at, (number, row) in enumerate(searched):
        if len(row) < 2:
            continue
        below = filled[at + 1][1] if at + 1 < len(filled) else {}
        distinct = len({_plain(v) for v in row.values()}) == len(row)
        if (len(row) >= 3 and distinct and _may_name_columns(row, _SHAPE_CHARS)
                and len(set(row) & set(below)) >= 2):
            return number, BY_SHAPE
        return None
    return None


def _filled_rows(cells: Cells) -> list[tuple[int, dict[int, str]]]:
    return [(number, held) for number in sorted(cells) if (held := _filled(cells[number]))]


def doubted_header(cells: Cells) -> tuple[int, str] | None:
    """(row, why) of the row that may name the columns of a sheet where code reads no names: the
    header that it reads from its shape only, else the first wide row of a table without one."""
    filled = _filled_rows(cells)
    first = _first_header(filled)
    if first is not None:
        if first[1] == BY_NAMES:
            return None
        return first[0], f"code reads row {first[0]} as a header from its shape only"
    wide = [number for number, row in filled if len(row) >= _TABULAR_CELLS]
    if len(wide) < _TABULAR_ROWS:
        return None
    return wide[0], (f"code finds no header row that names the columns of this table; row "
                     f"{wide[0]} is its first wide row")


def _headers(filled: Sequence[tuple[int, dict[int, str]]],
             judged: tuple[int, str] | None) -> dict[int, str]:
    """{row number: how it was found} of every header row of a sheet."""
    first = _first_header(filled) if judged is None else (judged[0], BY_DECISION)
    if first is None:
        return {}
    found = dict([first])
    main = next(row for number, row in filled if number == first[0])
    main_start = _plain(main[min(main)])
    previous: tuple[int, dict[int, str]] | None = None
    for number, row in filled:
        # A further table: every cell names a column, and the table is set apart or starts as
        # the main header does.
        if number not in found and _score(row) == len(row) >= _NAMES_OF_A_TABLE:
            apart = previous is None or previous[0] < number - 1 or len(previous[1]) == 1
            if apart or _plain(row[min(row)]) == main_start:
                found[number] = BY_NAMES
        previous = number, row
    if judged is not None and judged[1] == NO_HEADER:
        del found[judged[0]]
    return found


def _read_header(number: int, found_by: str, row: Mapping[int, str],
                 merges: Sequence[tuple[int, int, int, int]], mapping: bool,
                 filled: Counter[int]) -> Header:
    """`filled` counts, for each column, the rows of the table that hold a value in it."""
    columns = dict(row)
    # A name that is merged across columns names each of them.
    for top, left, _, right in merges:
        if top == number and left in columns:
            for column in range(left + 1, right + 1):
                columns.setdefault(column, columns[left])
    columns = dict(sorted(columns.items()))
    if not mapping or found_by == BY_SHAPE:
        return Header(number, found_by, columns)
    named = {column: _plain(name) for column, name in columns.items()}
    # Of several columns that name a field, the one that the table fills most; then the first.
    field = max((c for c, n in named.items()
                 if _FIELD_NAMED.fullmatch(n) and not _NOT_A_KEY.search(n)),
                key=lambda c: (filled[c], -c), default=None)
    key = min(named) if field is None else field
    attributes = tuple(
        c for c, n in named.items() if c != key
        and (_AUGMENT.search(n) or (not _MAPPED.search(n) and _ATTRIBUTE.search(n))))
    mapped = tuple(c for c in named if c != key and c not in attributes)
    unsigned = field is None and not any(_SIGNAL.search(named[c]) for c in mapped)
    if not mapped or (found_by == BY_NAMES and unsigned):
        return Header(number, found_by, columns)
    return Header(number, found_by, columns, key, mapped, attributes)


def layout(cells: Cells, *, mapping: bool, own: Cells | None = None,
           merges: Sequence[tuple[int, int, int, int]] = (),
           judged: Judged = UNJUDGED) -> Layout:
    """How one sheet is laid out.

    cells: every value of each row, also one that a merged range gives it.
    own: the values that stand in the row itself, when `cells` holds more.
    mapping: whether the sheet belongs to a mapping record, so that its rows may hold pairs.
    judged: the answers on the places where code is unsure.
    """
    own = cells if own is None else own
    filled = _filled_rows(cells)
    found = _headers(filled, judged.header)
    # {header row: how many rows of its table fill each column}. The rows above the first
    # header count with its table.
    counts: dict[int, Counter[int]] = {number: Counter() for number in found}
    table = min(found, default=0)
    for number, row in filled:
        if number in found:
            table = number
        elif found:
            counts[table].update(row.keys())
    plain = judged.header[0] if judged.header and judged.header[1] == PLAIN_HEADER else None
    headers = {number: _read_header(number, found[number], row, merges,
                                    mapping and number != plain, counts[number])
               for number, row in filled if number in found}
    ordered = tuple(headers[n] for n in sorted(headers))
    main = ordered[0] if ordered else None
    current: Header | None = None
    section: int | None = None
    rows = []
    for number in sorted(cells):
        if number in headers:
            current, section = headers[number], None
            rows.append(Row(number, HEADER, current))
            continue
        header = current or main
        alone = _filled(own.get(number, {}))
        if header is None:
            rows.append(Row(number, ROW))
        elif header.mapping and alone:
            column = next(iter(alone))
            doubt = False
            if len(alone) == 1 and column in (header.key, 1):
                why = None
                if current is None:
                    why = "it stands above the first header without the shape of the table"
                elif column != header.key:
                    why = "its one cell is not in the field column"
                elif merged_across(merges, number, column):
                    why = "its one cell is merged across columns"
                doubt = why is None
                if not (doubt and number in judged.fields):
                    section = number
                    rows.append(Row(number, SECTION, header, why=why, doubt=doubt))
                    continue
            values = _filled(cells[number])
            # Above the first header, only a row with the shape of the table is a row of it.
            belongs = current is not None or (
                header.key in values and sum(c in values for c in header.attributes) >= 2)
            rows.append(Row(number, FIELD if belongs else PREAMBLE,
                            header if belongs else None, section, doubt=doubt))
        elif current is None:
            rows.append(Row(number, PREAMBLE))
        else:
            rows.append(Row(number, ROW, current))
    return Layout(ordered, tuple(rows))
