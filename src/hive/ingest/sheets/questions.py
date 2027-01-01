"""The two questions that a sheet may put on the escalation ladder, and their answers.

An extraction calls no model, so it only records a question. `decide` puts it to Jev, and from
there it climbs the ladder as any other decision does. A question about content that may hold
credentials goes straight to the person queue instead, and no model sees it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from hive.ingest.ladder import HEADER_ROW, TITLE_ROW
from hive.ingest.ledger import Entry
from hive.ingest.sheets import layout

INSTRUCTIONS = {
    HEADER_ROW: "Does the row in `row` name the columns of the sheet in `sheet`? `rows_before` "
                "and `rows_after` are its neighbours. Judge by what the cells hold.",
    TITLE_ROW: "The row in `row` holds only one value, in the column that names the fields of "
               "the table under `header`. Is it the title of a group of rows, or a field that "
               "has no other value? Judge by `rows_before` and `rows_after`.",
}
OPTIONS = {
    layout.MAPPING_HEADER: "The row names the columns of a field mapping: each row below it holds "
                           "a field and its mapping values.",
    layout.PLAIN_HEADER: "The row names the columns of a table that maps no field.",
    layout.NO_HEADER: "The row is data or a title. It names no columns.",
    layout.A_TITLE: "The row is the title of a group of the rows below it.",
    layout.A_FIELD: "The row names a field of the table.",
}


def options(kind: str, mapping: bool) -> dict[str, str]:
    """The options of a question of a mapping record, or of a table record."""
    if kind == TITLE_ROW:
        names = [layout.A_TITLE, layout.A_FIELD]
    else:
        names = [layout.MAPPING_HEADER] if mapping else []
        names += [layout.PLAIN_HEADER, layout.NO_HEADER]
    return {name: OPTIONS[name] for name in names}


@dataclass(frozen=True)
class Verdict:
    """Where the decision on one question stands. `choice` is None while it waits."""

    decision: str
    choice: str | None = None
    actor: str | None = None


# (kind of the question, number of the sheet, row)
Place = tuple[str, int, int]


@dataclass
class Question:
    """A question that no decision covers yet, and the element that waits for it."""

    kind: str
    sheet: int
    row: int
    why: str
    # What a judge is shown of the sheet, with its secrets masked. None when no model may see it.
    state: dict[str, Any] | None
    element: Entry
