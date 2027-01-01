"""Velocity templates and ZPL label templates."""
from __future__ import annotations

from hive.ingest.handlers.base import FormatHandler


class TemplateHandler(FormatHandler):
    name = "template"
    certain = frozenset({"velocity", "zpl"})
