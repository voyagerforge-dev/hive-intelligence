"""The check of a transcription: every label that Claude read must be in the text of the files.

A label counts as found when the files or OCR hold it as written, apart from case, punctuation
and line breaks; when OCR read each of its words in the picture; or when a line of OCR differs
from it by a few misread characters.

Semantic status symbols (checkmarks and crosses) are normalized to canonical tokens before
punctuation stripping so missing symbols are never silently ignored. Fuzzy matching requires
exact matching of numeric/code digit sequences and status symbols so sibling identifiers never
blur together. A `×` that is part of a number is a multiplication sign and reads as `x`.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from difflib import SequenceMatcher

_SYMBOLS = str.maketrans({
    "\u2713": " symcheck ",  # ✓
    "\u2714": " symcheck ",  # ✔
    "\u2611": " symcheck ",  # ☑
    "\u2705": " symcheck ",  # ✅
    "\u2717": " symcross ",  # ✗
    "\u2718": " symcross ",  # ✘
    "\u00d7": " symcross ",  # ×
    "\u2715": " symcross ",  # ✕
    "\u2716": " symcross ",  # ✖
    "\u274c": " symcross ",  # ❌
})
_STATUS_TOKENS = frozenset({"symcheck", "symcross"})
_TIMES = re.compile(r"(?<=\d)\u00d7|\u00d7(?=\d)|(?<=\d )\u00d7(?= \d)")
_APART = re.compile(r"[\W_]+")
_DIGITS = re.compile(r"\d+")
# Shorter labels leave too little to compare loosely.
_LOOSE = 6
_ALIKE = 0.85


def _plain(text: str) -> str:
    return _APART.sub(" ", _TIMES.sub("x", text).translate(_SYMBOLS).casefold()).strip()


def _numeric_tokens(plain: str) -> list[str]:
    """Every contiguous digit sequence in order."""
    return _DIGITS.findall(plain)


def _status_tokens(plain: str) -> list[str]:
    """Every canonical status symbol token in order."""
    return [token for token in plain.split() if token in _STATUS_TOKENS]


def _joined_hit(compact: str, text: str) -> bool:
    """Substring match in space-stripped text that does not cut through a digit sequence."""
    start = 0
    while (at := text.find(compact, start)) >= 0:
        before = at > 0 and compact[0].isdigit() and text[at - 1].isdigit()
        end = at + len(compact)
        after = end < len(text) and compact[-1].isdigit() and text[end].isdigit()
        if not before and not after:
            return True
        start = at + 1
    return False


def unfound(labels: Sequence[str], texts: Sequence[str], ocr: Sequence[str]) -> list[str]:
    """The labels that are nowhere in `texts`, the text of the files, nor in `ocr`, the lines
    that OCR read in the picture."""
    lines = [_plain(line) for line in ocr]
    line_digits = [_numeric_tokens(line) for line in lines]
    line_status = [_status_tokens(line) for line in lines]
    whole = [f" {_plain(text)} " for text in texts] + [f" {' '.join(lines)} "]
    whole += [f" {line} " for line in lines]
    # OCR loses and adds spaces.
    joined = [text.replace(" ", "") for text in whole]
    words = set(" ".join(lines).split())

    def found(raw_label: str, label: str) -> bool:
        # 1. Exact-first match (after case/punctuation/symbol normalization).
        if any(f" {label} " in text for text in whole):
            return True
        # 2. Bag-of-words match across OCR lines, requiring any digit-bearing code token to
        #    appear intact so sibling IDs cannot assemble from unrelated lines.
        raw_code_tokens = [_plain(tok) for tok in raw_label.split() if _DIGITS.search(tok)]
        codes_intact = all(
            any(f" {tok} " in text for text in whole) for tok in raw_code_tokens if tok
        )
        if codes_intact and all(word in words for word in label.split()):
            return True
        if len(label) < _LOOSE:
            return False
        # 3. Space-insensitive exact match (respecting digit boundaries).
        compact = label.replace(" ", "")
        if any(_joined_hit(compact, text) for text in joined):
            return True
        # 4. Fuzzy fallback, gated on identical numeric/code tokens and status symbols.
        wanted_digits = _numeric_tokens(label)
        wanted_status = _status_tokens(label)
        return any(
            digits == wanted_digits
            and status == wanted_status
            and SequenceMatcher(None, label, line, autojunk=False).ratio() >= _ALIKE
            for line, digits, status in zip(lines, line_digits, line_status, strict=True)
        )

    return [
        label for label in labels
        if (plain := _plain(label)) and not found(label, plain)
    ]
