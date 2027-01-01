"""The cards that may be the place of an element, found by code: cards that cite its record,
that share one of its technical names, or that share its words."""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from functools import lru_cache

from hive.gen.records import parse_id
from hive.ingest.placement import identifiers
from hive.ingest.placement.corpus import CORRECTION, Card
from hive.ingest.placement.elements import Item

# How many cards one question offers: normally LIMIT, or up to MAX_LIMIT when scores at the
# cutoff are close so owning cards are not crowded out by generic cards.
LIMIT = 10
MAX_LIMIT = 12
_CLOSE_SCORE_RATIO = 0.85
THIS_ELEMENT, THIS_RECORD = "this element", "this record"
# A word weighs more the fewer cards hold it, as in BM25. A word in the name, the title or the
# description of a card says what the card is about: it weighs by how few cards are about it. A
# word anywhere in a card counts less the longer the card is, because a long card says many
# words. The constants are the usual ones of BM25, with each word counted once.
_HEAD, _K, _LENGTH = 3.0, 1.2, 0.75
# What an element says in plain words says what it is about. The words that stand only inside its
# technical names weigh less: `ALL_LoadCancelPallet` is about a pallet, not about any load.
_IN_NAMES = 0.25
# Codes in the element's own fields/text weigh less than codes in its record path or heading.
_VALUE_CODE_WEIGHT = 0.5
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+|[^\W\d_]+")
# Generic short alphanumeric document/component codes such as EX04, DC01, GAP15, EX-04, GAP 15.
# Requires 2-5 letters so single-letter prefixes (v1, t1, r1, m01) do not match.
_CODE = re.compile(
    r"(?<![A-Za-z0-9])(?:([A-Za-z]{2,5})[-_]?(\d{1,4})|([A-Z]{2,5}) (\d{1,4}))(?![A-Za-z0-9])"
)
_STOPWORDS = frozenset([
    "a", "all", "an", "and", "any", "are", "as", "at", "be", "been", "by", "can", "do", "for",
    "from", "has", "have", "if", "in", "into", "is", "it", "its", "new", "no", "none", "not",
    "of", "on", "or", "per", "set", "that", "the", "their", "then", "there", "these", "this",
    "to", "use", "used", "via", "was", "when", "where", "which", "will", "with", "yes",
])
# Generic document-structure, encoding, protocol and calendar prefixes that are not component codes.
_CODE_STOP_PREFIXES = frozenset({
    "apr", "aug", "base", "ch", "col", "cy", "dec", "doc", "feb", "fig", "fy", "http", "https",
    "id", "ids", "iso", "item", "jan", "jul", "jun", "line", "mar", "may", "md", "no", "nov",
    "num", "oct", "page", "part", "rev", "rfc", "row", "sec", "sep", "sept", "sha", "ssl", "step",
    "tab", "table", "tls", "utf", "ver", "vol",
})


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


def codes(text: str) -> frozenset[str]:
    """Generic short alphanumeric document/component codes in `text`, normalized."""
    found: set[str] = set()
    for match in _CODE.finditer(text):
        prefix = (match.group(1) or match.group(3)).casefold()
        digits = match.group(2) or match.group(4)
        if prefix in _STOPWORDS or prefix in _CODE_STOP_PREFIXES:
            continue
        number = int(digits)
        if len(digits) == 4 and 1900 <= number <= 2100:
            continue
        found.add(f"{prefix}{number}")
    return frozenset(found)


def _codes_of_texts(texts: Iterable[str]) -> frozenset[str]:
    found: set[str] = set()
    for text in texts:
        if text:
            found.update(codes(text))
    return frozenset(found)


def _card_codes(card: Card) -> frozenset[str]:
    """Document/component codes declared by a card's identifier, title or tags."""
    relative_id = card.id.removeprefix(f"{card.folder}/")
    raw_tags = card.front.get("tags")
    tags = " ".join(str(t) for t in raw_tags) if isinstance(raw_tags, list) else str(raw_tags or "")
    return _codes_of_texts((relative_id, card.title, tags))


def _item_codes(item: Item) -> tuple[frozenset[str], frozenset[str]]:
    """(codes in the element's record path/source/heading, codes standing only in its values)"""
    record_tail = item.record.partition("/")[2] or item.record
    context = _codes_of_texts((record_tail, item.source, item.section))
    in_values = _codes_of_texts(item.values) - context
    return context, in_values


_Rank = tuple[bool, bool, float, float, bool, float]


def _is_close(candidate: _Rank, cutoff: _Rank) -> bool:
    """Whether `candidate` is close enough to `cutoff` to keep beyond LIMIT."""
    if candidate[:2] != cutoff[:2]:
        return False
    if cutoff[2] > 0:
        return candidate[2] >= cutoff[2] * _CLOSE_SCORE_RATIO
    if cutoff[3] > 0:
        return candidate[3] >= cutoff[3] * _CLOSE_SCORE_RATIO
    if cutoff[4]:
        return candidate[4] and (cutoff[5] == 0 or candidate[5] >= cutoff[5] * _CLOSE_SCORE_RATIO)
    return cutoff[5] > 0 and candidate[5] >= cutoff[5] * _CLOSE_SCORE_RATIO


@dataclass(frozen=True)
class Candidate:
    card: Card
    # The names of the element that the card holds, in the order of the element.
    shares: list[str]
    # Whether the card holds the element: see `identifiers.holds`.
    holds: bool
    cites: str | None
    # Normalized document/component codes shared by the element and the card's id/title/tags.
    codes: tuple[str, ...] = ()


class Index:
    """The cards of one scope, ready to be searched."""

    def __init__(self, cards: Sequence[Card]):
        self.cards = list(cards)
        self._body = {c.id: terms(c.text) for c in self.cards}
        self._head = {c.id: terms(" ".join((c.id.rsplit("/", 1)[-1], c.title,
                                            c.description, str(c.front.get("tags") or ""))))
                      for c in self.cards}
        self._codes = {c.id: _card_codes(c) for c in self.cards}
        self._weight = _weights(list(self._body.values()))
        self._about = _weights(list(self._head.values()))
        self._code_weight = _weights(list(self._codes.values()))
        mean = sum(map(len, self._body.values())) / max(1, len(self.cards))
        self._saturated = {
            card: (_K + 1) / (1 + _K * (1 - _LENGTH + _LENGTH * len(held) / max(1.0, mean)))
            for card, held in self._body.items()}

    def _score(self, wanted: frozenset[str], card: str) -> float:
        """How much a card shares the words of an element."""
        anywhere = sum(self._weight[t] for t in wanted & self._body[card])
        about = sum(self._about[t] for t in wanted & self._head[card])
        return anywhere * self._saturated[card] + _HEAD * about

    def _code_score(self, context: frozenset[str], in_values: frozenset[str],
                    card: str) -> tuple[float, tuple[str, ...]]:
        """How strongly a card's identifier, title or tags match the element's codes."""
        held = self._codes[card]
        if not held:
            return 0.0, ()
        ctx_hits = context & held
        val_hits = in_values & held
        if not (ctx_hits or val_hits):
            return 0.0, ()
        score = (sum(self._code_weight[c] for c in ctx_hits)
                 + _VALUE_CODE_WEIGHT * sum(self._code_weight[c] for c in val_hits))
        return score, tuple(sorted(ctx_hits) + sorted(val_hits))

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
        ctx_codes, val_codes = _item_codes(item)
        found: list[tuple[_Rank, Candidate]] = []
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
            code_score, matched_codes = self._code_score(ctx_codes, val_codes, card.id)
            score = self._score(plain, card.id) + _IN_NAMES * self._score(in_names, card.id)
            if not (cites or shares or code_score or score):
                continue
            holds = identifiers.holds(item.names, item.counts, card.words)
            rank: _Rank = (
                cites == THIS_ELEMENT, holds, code_score, weight, cites == THIS_RECORD, score
            )
            found.append((rank, Candidate(card, shares, holds, cites, matched_codes)))
        found.sort(key=lambda pair: pair[1].card.id)
        found.sort(key=lambda pair: pair[0], reverse=True)
        keep = min(len(found), LIMIT)
        if keep == LIMIT and len(found) > LIMIT:
            cutoff = found[LIMIT - 1][0]
            while keep < min(len(found), MAX_LIMIT) and _is_close(found[keep][0], cutoff):
                keep += 1
        return [candidate for _, candidate in found[:keep]]
