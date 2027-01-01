"""Diagram files, slide decks and pictures."""
from __future__ import annotations

from hive.ingest.handlers.base import FormatHandler


class DiagramHandler(FormatHandler):
    name = "diagram"
    certain = frozenset({
        "vsdx", "vsd", "pptx", "bpmn", "drawio", "emf", "wmf",
        "png", "jpeg", "gif", "bmp", "tiff", "webp",
    })
    probable = frozenset({"svg", "heif"})
    why_probable = "a picture format with no reader chosen yet"
