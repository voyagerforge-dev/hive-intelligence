"""ZIP archives."""
from __future__ import annotations

from hive.ingest.handlers.base import FormatHandler


class ArchiveHandler(FormatHandler):
    name = "archive"
    certain = frozenset({"zip"})
