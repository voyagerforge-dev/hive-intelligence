"""Spreadsheets and CSV files whose header row reads like a field mapping."""
from __future__ import annotations

from hive.ingest.handlers.base import FormatHandler


class MappingHandler(FormatHandler):
    name = "mapping"
    probable = frozenset({"xlsx", "xlsb", "xls", "csv"})
    why_probable = "a field mapping or another table; the header row is not read yet"
    # The formats that are extracted into mapping records.
    extracts = frozenset({"xlsx", "csv"})
