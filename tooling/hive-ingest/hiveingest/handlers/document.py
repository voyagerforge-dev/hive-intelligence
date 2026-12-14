"""Documents: Word files, PDF, HTML, Markdown and plain text."""
from __future__ import annotations

from pathlib import PurePosixPath
from types import MappingProxyType

from hiveingest.handlers.base import Claim, FileContext, FormatHandler


class DocumentHandler(FormatHandler):
    name = "document"
    certain = frozenset({"docx", "doc", "pdf", "html", "mhtml", "markdown"})
    # {format: the handlers whose files of that format are extracted into document records}.
    # A deck belongs to the diagram handler; its text and tables are still a document.
    extracts = MappingProxyType({
        "docx": ("document",), "pdf": ("document",), "html": ("document",),
        "markdown": ("document",), "text": ("document",), "json": ("document",),
        "pptx": ("document", "diagram"),
    })

    def supports_pin(self, fmt: str) -> bool:
        return self.name in self.extracts.get(fmt, ())

    def claim(self, file: FileContext) -> Claim:
        if file.detection.format != "text":
            return super().claim(file)
        ext = PurePosixPath(file.relative).suffix.lower()
        if ext in {".txt", ".text", ".rst"}:
            return Claim("certain", f"plain text with extension {ext}")
        return Claim("probable", "plain text under an extension that does not say it is prose")
