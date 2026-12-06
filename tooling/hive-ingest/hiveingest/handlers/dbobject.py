"""SQL DDL, the input of hive-dbparse."""
from __future__ import annotations

from hiveingest.handlers.base import FormatHandler


class DbObjectHandler(FormatHandler):
    name = "dbobject"
    certain = frozenset({"sql-ddl"})
    probable = frozenset({"sql"})
    why_probable = "a SQL file whose first statement is not DDL"
