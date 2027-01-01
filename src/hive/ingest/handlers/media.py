"""Video and audio."""
from __future__ import annotations

from hive.ingest.handlers.base import FormatHandler


class MediaHandler(FormatHandler):
    name = "media"
    certain = frozenset({
        "mp4", "quicktime", "m4a", "matroska", "avi", "wav", "mp3", "ogg", "flac",
    })
