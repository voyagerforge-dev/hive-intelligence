"""ZIP archives."""
from __future__ import annotations

from hiveingest.handlers.base import FormatHandler


class ArchiveHandler(FormatHandler):
    name = "archive"
    certain = frozenset({"zip"})
