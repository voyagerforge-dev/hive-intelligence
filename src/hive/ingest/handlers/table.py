"""Every other spreadsheet: test scripts, tracking matrices and the like."""
from __future__ import annotations

from hive.ingest.handlers.base import FormatHandler


class TableHandler(FormatHandler):
    name = "table"
    probable = frozenset({"xlsx", "xlsb", "xls", "csv"})
    why_probable = "a field mapping or another table; the header row is not read yet"
    # The formats that are extracted into table records.
    extracts = frozenset({"xlsx", "csv"})
