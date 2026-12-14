"""The contract every file handler follows.

A handler class answers one question: does this file belong to it? The probe, the extraction
and the check of a document record are in `hiveingest.document`, and those of a mapping record
or a table record are in `hiveingest.sheets`. API records come from hive-apispec, through
`ApiHandler.extract`.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from hiveingest.detect import Detection

Strength = Literal["certain", "probable", "no"]


@dataclass(frozen=True)
class Claim:
    strength: Strength
    evidence: str


NO = Claim("no", "")


@dataclass(frozen=True)
class FileContext:
    """What a handler may look at when it decides."""

    path: Path
    relative: str
    size: int
    sha256: str
    detection: Detection


class Handler(ABC):
    name: str

    @abstractmethod
    def claim(self, file: FileContext) -> Claim:
        """`certain` when the file is this handler's, `probable` when it may be, else `no`."""

    def supports_pin(self, fmt: str) -> bool:
        """Whether an explicit routing pin may send a file of `fmt` to this handler."""
        return True


class FormatHandler(Handler):
    """A handler that can decide from the detected format alone."""

    certain: frozenset[str] = frozenset()
    probable: frozenset[str] = frozenset()
    why_probable: str = ""

    def claim(self, file: FileContext) -> Claim:
        fmt = file.detection.format
        if fmt in self.certain:
            return Claim("certain", f"claims format {fmt}")
        if fmt in self.probable:
            return Claim("probable", f"format {fmt}: {self.why_probable}")
        return NO

    def supports_pin(self, fmt: str) -> bool:
        return fmt in self.certain or fmt in self.probable
