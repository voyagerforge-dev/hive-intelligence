"""Technical names, and which of them tell whether a card holds an element.

A card holds an element if it holds one of the element's own names: a technical name that no
other element of the record has. A name that many rows share, such as a broker, says nothing
about one row. If an element has own full names, with an underscore, such as a queue or a topic,
only these count: a camel case word such as `loadBatch` can stand on a card about something
else. If an element has no name of its own, a card holds it only with all its names.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Iterable

# `VENDORS_IN_Q`, `StoreVendorBatch`, `shipToDepot`, `ACMELabelOrder`. A single capital word is no
# name, and neither is a plural of capitals such as `SKUs`.
_NAME = re.compile(
    r"(?<![\w{}])(?:[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9{}]+)+|[a-z]+[A-Z][A-Za-z0-9]*"
    r"|(?:[A-Z][a-z0-9]+){2,}|[A-Z][A-Z0-9]+(?=[A-Z][a-z]{2})[A-Za-z0-9]*)(?!\w)")
_RUN = re.compile(r"\w+")

GAP, HELD, UNKNOWN = "gap", "held", "unknown"
HOLDINGS = (GAP, HELD, UNKNOWN)


def names(texts: Iterable[str]) -> list[str]:
    """The technical names of some texts, each once, in reading order."""
    found: dict[str, str] = {}
    for text in texts:
        for name in _NAME.findall(text):
            found.setdefault(name.casefold(), name)
    return list(found.values())


def words(text: str) -> frozenset[str]:
    """Every word and every technical name of a text, as a name is looked up in it."""
    plain = text.replace("\\_", "_")
    return frozenset(w.casefold() for w in (*_RUN.findall(plain), *_NAME.findall(plain)))


def frequencies(elements: Iterable[Iterable[str]]) -> Counter[str]:
    """In how many elements of a record each name stands."""
    return Counter(name for held in elements for name in {n.casefold() for n in held})


def holds(found: list[str], counts: Counter[str], card: Collection[str]) -> bool:
    """Whether a card with the words `card` holds an element with the names `found`."""
    if not found:
        return False
    own = [n for n in found if counts[n.casefold()] <= 1]
    own = [n for n in own if "_" in n] or own
    if own:
        return any(n.casefold() in card for n in own)
    return all(n.casefold() in card for n in found)
