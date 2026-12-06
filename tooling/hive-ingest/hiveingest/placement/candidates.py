"""The cards that may be the place of an element, found by code: cards that cite its record,
that share one of its technical names, or that share its words."""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache

from hivegen.records import parse_id

from hiveingest.placement import identifiers
from hiveingest.placement.corpus import CORRECTION, Card
from hiveingest.placement.elements import Item

# How many cards one question offers.
LIMIT = 8
THIS_ELEMENT, THIS_RECORD = "this element", "this record"
# A word weighs more the fewer cards hold it, as in BM25. A word in the name, the title or the
# description of a card says what the card is about: it weighs by how few cards are about it. A
# word anywhere in a card counts less the longer the card is, because a long card says many
# words. The constants are the usual ones of BM25, with each word counted once.
_HEAD, _K, _LENGTH = 3.0, 1.2, 0.75
# What an element says in plain words says what it is about. The words that stand only inside its
# technical names weigh less: `ALL_LoadCancelPallet` is about a pallet, not about any load.
_IN_NAMES = 0.25
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+|[^\W\d_]+")
_STOPWORDS = frozenset([
    "a", "all", "an", "and", "any", "are", "as", "at", "be", "been", "by", "can", "do", "for",
    "from", "has", "have", "if", "in", "into", "is", "it", "its", "new", "no", "none", "not",
    "of", "on", "or", "per", "set", "that", "the", "their", "then", "there", "these", "this",
    "to", "use", "used", "via", "was", "when", "where", "which", "will", "with", "yes",
])


# Endings that are cut, so that `creation`, `creates` and `create` meet.
_ENDINGS = ("ion", "ing", "ed", "e")
_STEM = 4


@lru_cache(maxsize=100_000)
def _term(word: str) -> str:
    word = word.casefold()
    if len(word) > 3 and word.endswith("s") and word[-2] != "s":
        word = word[:-1]
    return next((word[: -len(end)] for end in _ENDINGS
                 if word.endswith(end) and len(word) - len(end) >= _STEM), word)


def _words_of(item: Item) -> tuple[frozenset[str], frozenset[str]]:
    """(the words that an element says plainly, those that stand only inside its names)"""
    text = " ".join(item.values)
    for name in sorted(item.names, key=len, reverse=True):
        text = text.replace(name, " ")
    plain = terms(text)
    return plain, terms(" ".join(item.names)) - plain


def _weights(held: Sequence[frozenset[str]]) -> dict[str, float]:
    """The inverse document frequency of each word over the word sets of the cards."""
    frequency = Counter(t for words in held for t in words)
    return {t: math.log(1 + (len(held) - n + 0.5) / (n + 0.5)) for t, n in frequency.items()}


def terms(text: str) -> frozenset[str]:
    """The words of a text, with identifiers cut into their parts."""
    return frozenset(_term(w) for w in _WORD.findall(text)
                     if len(w) > 1 and w.casefold() not in _STOPWORDS)


@dataclass(frozen=True)
class Candidate:
    card: Card
    # The names of the element that the card holds, in the order of the element.
    shares: list[str]
    # Whether the card holds the element: see `identifiers.holds`.
    holds: bool
    cites: str | None


class Index:
    """The cards of one scope, ready to be searched."""

    def __init__(self, cards: Sequence[Card]):
        self.cards = list(cards)
        self._body = {c.id: terms(c.text) for c in self.cards}
        self._head = {c.id: terms(" ".join((c.id.rsplit("/", 1)[-1], c.title,
                                            c.description, str(c.front.get("tags") or ""))))
                      for c in self.cards}
        self._weight = _weights(list(self._body.values()))
        self._about = _weights(list(self._head.values()))
        mean = sum(map(len, self._body.values())) / max(1, len(self.cards))
        self._saturated = {
            card: (_K + 1) / (1 + _K * (1 - _LENGTH + _LENGTH * len(held) / max(1.0, mean)))
            for card, held in self._body.items()}

    def _score(self, wanted: frozenset[str], card: str) -> float:
        """How much a card shares the words of an element."""
        anywhere = sum(self._weight[t] for t in wanted & self._body[card])
        about = sum(self._about[t] for t in wanted & self._head[card])
        return anywhere * self._saturated[card] + _HEAD * about

    def missing(self, item: Item) -> list[str]:
        """The names of an element that no card of the scope holds."""
        return [n for n in item.names
                if not any(n.casefold() in c.words for c in self.cards)]

    def holding(self, item: Item) -> str:
        if not item.names:
            return identifiers.UNKNOWN
        held = any(identifiers.holds(item.names, item.counts, c.words) for c in self.cards)
        return identifiers.HELD if held else identifiers.GAP

    def candidates(self, item: Item) -> list[Candidate]:
        """The best places for an element, best first. A correction card is never a place."""
        element = parse_id(item.id)
        assert element is not None
        plain, in_names = _words_of(item)
        found = []
        for card in self.cards:
            if card.kind == CORRECTION:
                continue
            cites = None
            if (element.record, element.anchor) in card.cited:
                cites = THIS_ELEMENT
            elif any(record == element.record for record, _ in card.cited):
                cites = THIS_RECORD
            shares = [n for n in item.names if n.casefold() in card.words]
            weight = sum(1 / max(1, item.counts[n.casefold()]) for n in shares)
            score = self._score(plain, card.id) + _IN_NAMES * self._score(in_names, card.id)
            if not (cites or shares or score):
                continue
            holds = identifiers.holds(item.names, item.counts, card.words)
            rank = (cites == THIS_ELEMENT, holds, weight, cites == THIS_RECORD, score)
            found.append((rank, Candidate(card, shares, holds, cites)))
        found.sort(key=lambda pair: pair[1].card.id)
        found.sort(key=lambda pair: pair[0], reverse=True)
        return [candidate for _, candidate in found[:LIMIT]]
