"""The check of a transcription: every label that Claude read must be in the text of the files.

A label counts as found when the files or OCR hold it as written, apart from case, punctuation
and line breaks; when OCR read each of its words in the picture; or when a line of OCR differs
from it by a few misread characters.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from difflib import SequenceMatcher

_APART = re.compile(r"[\W_]+")
# Shorter labels leave too little to compare loosely.
_LOOSE = 6
_ALIKE = 0.85


def _plain(text: str) -> str:
    return _APART.sub(" ", text.casefold()).strip()


def unfound(labels: Sequence[str], texts: Sequence[str], ocr: Sequence[str]) -> list[str]:
    """The labels that are nowhere in `texts`, the text of the files, nor in `ocr`, the lines
    that OCR read in the picture."""
    lines = [_plain(line) for line in ocr]
    whole = [f" {_plain(text)} " for text in texts] + [f" {' '.join(lines)} "]
    whole += [f" {line} " for line in lines]
    # OCR loses and adds spaces.
    joined = [text.replace(" ", "") for text in whole]
    words = set(" ".join(lines).split())

    def found(label: str) -> bool:
        if any(f" {label} " in text for text in whole):
            return True
        if all(word in words for word in label.split()):
            return True
        if len(label) < _LOOSE:
            return False
        return (any(label.replace(" ", "") in text for text in joined)
                or any(SequenceMatcher(None, label, line, autojunk=False).ratio() >= _ALIKE
                       for line in lines))

    return [label for label in labels if _plain(label) and not found(_plain(label))]
