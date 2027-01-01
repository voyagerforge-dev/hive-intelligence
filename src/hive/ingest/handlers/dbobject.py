"""SQL DDL and MySQL information_schema.COLUMNS workbooks, the inputs of hive-dbparse."""
from __future__ import annotations

from hive.ingest.handlers.base import FormatHandler


class DbObjectHandler(FormatHandler):
    name = "dbobject"
    certain = frozenset({"sql-ddl", "information-schema-xlsx"})
    probable = frozenset({"sql"})
    why_probable = "a SQL file whose first statement is not DDL"
