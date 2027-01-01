"""The few ways two readings of one text are compared."""
from __future__ import annotations

import re
import unicodedata

# Soft hyphens and zero-width marks carry no content.
_INVISIBLE = dict.fromkeys((0x00AD, 0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF))


# Stands where the source holds a symbol, which a reader may write in a way of its own.
SYMBOL = "\ue000"


def found(source: str, read: str) -> bool:
    """Whether `read` holds the source text. Only its symbols may differ."""
    return all(part in read for part in source.split(SYMBOL) if part.strip())


def printable(source: str) -> str:
    return source.replace(SYMBOL, "?")


def collapse(text: str) -> str:
    """Runs of white space as one space. A split word stays split."""
    return " ".join(unicodedata.normalize("NFC", text).translate(_INVISIBLE).split())


def squash(text: str) -> str:
    """No white space at all, to find a paragraph that a reader cut into several items."""
    return "".join(collapse(text).split())


def slug(heading: str) -> str:
    words = re.sub(r"[\W_]+", "-", heading.casefold().replace("&", " and ")).strip("-")
    return words[:80].rstrip("-") or "untitled"
