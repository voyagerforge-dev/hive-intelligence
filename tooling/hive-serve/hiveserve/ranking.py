"""Keyword ranking for `find_concepts`, the LLM-free concept-search door.

`find_concepts` used to score a card by counting how many raw whitespace-split query
tokens appeared as *substrings* of its joined text. Measured over a real corpus with
labelled questions, that scorer often matched the right card but left it out of the top 20,
and it got worse as the corpus grew. Four things caused that, and this module fixes all
four:

* **Punctuation stuck to query tokens.** `"...in release 12?"` split on whitespace yields
  `12?`, which matches nothing - and the discarded token is usually the most specific word
  in the question. Tokenising on runs of letters and digits after lowercasing keeps it.
* **No stopword removal.** `in`, `and`, `a` scored exactly as much as the topic word, so
  the median question "matched" nearly the whole corpus.
* **Substring containment.** `t in hay` let `at` match inside `catalogue` and `it` match
  inside `activity`; whole-token matching is what a reader means by a word appearing.
* **Undifferentiated integer scores.** Many rows tied, so the alphabetical
  tie-break on id did most of the ordering. Inverse document frequency makes a rare word
  worth more than a ubiquitous one, and sublinear term frequency rewards a row that says
  the word repeatedly without letting repetition run away.

Still deliberately absent: embeddings, a network call, any runtime dependency beyond the
standard library, and any persistent state. Document frequencies are computed per call
from the candidate cards the caller passes in, which is the collection actually being
ranked - so a product-filtered search weights terms against that subset.

Body terms supplement metadata matches at half the smaller metadata/body idf weight, once
per distinct word and only when metadata did not already match that word. Repeated prose
cannot amplify a score, and adding a body does not change metadata's score component.
The resolver caches immutable body terms so warm queries neither reread nor tokenize bodies.

`find_db_objects` is not on this scorer: its rows are schema object names rather than prose,
so reaching one by a fragment of a half-remembered name (`alloc` finding `ALLOCATION`) is what
that door is for, and whole-token matching takes exactly that away. `hiveserve.dbobjects` has
its own scorer that reuses `tokenize` from here and adds identifier splitting, a light stem
and fragment matching.
"""
from __future__ import annotations

import math
import re
from collections import Counter

# Any letter or digit, in any script: `[^\W_]` is `\w` without the underscore, so an
# underscore keeps separating words (`SALES_ALLOC` is two terms) while CJK, Cyrillic, Greek
# and accented Latin stop being discarded. An ASCII-only class silently made concept search
# return nothing at all for a corpus not written in the Latin alphabet.
_WORD = re.compile(r"[^\W_]+")

# A small fixed English function-word list. Deliberately not a linguistic stopword corpus:
# these are the words that carried most of the old scorer's mass across the measured
# questions ('in' alone matched nearly the whole corpus), and nothing longer is needed.
# Domain vocabulary is never listed here - discrimination between domain words is idf's
# job, not this list's.
STOPWORDS = frozenset([
    "a", "an", "and", "are", "as", "at", "be", "but", "by", "can", "do", "does", "for",
    "from", "how", "i", "if", "in", "is", "it", "its", "of", "on", "or", "that", "the",
    "their", "them", "then", "there", "these", "they", "this", "to", "was", "what",
    "when", "where", "which", "who", "why", "will", "with",
])


def tokenize(text: str | None) -> list[str]:
    """Lowercase, split on runs of letters/digits, drop stopwords.

    Splitting on runs of letters and digits is what strips punctuation, and it is also what
    gives a card id its words: `widget/calibration-priority-rules` becomes the same four
    tokens a title would, which is why an id that restates the query ranks the card first.

    A term is that run and nothing smaller: no word segmentation happens here, so a
    space-free script such as Japanese is tokenised at run level rather than at word level.
    Query and card text go through this same function, so such a run still matches itself.
    """
    return [t for t in _WORD.findall((text or "").lower()) if t not in STOPWORDS]


def _facet_terms(card: dict) -> list[str]:
    """The extra searchable terms a card's `tags` (a flat list) and `facets` (a mapping of
    dimension to value or values) contribute.

    Indexing these is the deterministic recall floor of the candidate union: a paraphrase
    that shares a synonym with the card matches it even when the title and description never
    use that word, and it needs no query-time model. A card with neither field contributes
    nothing to the metadata score."""
    terms: list[str] = []
    for tag in card.get("tags") or []:
        if isinstance(tag, str):
            terms.append(tag)
    facets = card.get("facets")
    if isinstance(facets, dict):
        for value in facets.values():
            if isinstance(value, str):
                terms.append(value)
            elif isinstance(value, list):
                terms.extend(item for item in value if isinstance(item, str))
    return terms


def _card_tokens(card: dict) -> list[str]:
    return tokenize(" ".join([card.get("title") or "", card.get("description") or "",
                              card.get("id") or "", *_facet_terms(card)]))


def matching_words(query_terms: set[str], card: dict) -> list[str]:
    """The distinct query words that would contribute to this card's score."""
    searchable = set(_card_tokens(card)) | card.get("_body_terms", frozenset())
    return sorted(query_terms.intersection(searchable))


def score_cards(query: str, cards: list[dict]) -> list[tuple[float, dict]]:
    """Every card that matches `query`, with its score, in the order `cards` were given.

    Metadata uses title, description, id and `tags`/`facets` (see `_facet_terms`).
    Cached body terms add missing query words without repetition or length boosts.
    The caller orders the result:
    `hiveserve.candidates.rank_search`
    sorts by score and breaks ties deterministically.

    A query of only stopwords (or only punctuation) has no terms and matches nothing, so
    the result is empty rather than the whole collection.
    """
    terms = set(tokenize(query))
    if not terms:
        return []

    counted = [(c, Counter(_card_tokens(c))) for c in cards]
    total = len(counted)
    if not total:
        return []

    doc_freq: Counter[str] = Counter()
    for _, tf in counted:
        doc_freq.update(t for t in terms if t in tf)

    # Smoothed idf, always positive: a term in every card still counts for something, a term
    # in one card counts for much more. Sublinear tf keeps a card that repeats a word ahead of
    # one that mentions it once without letting a long description win on repetition alone.
    idf = {t: math.log((1 + total) / (1 + doc_freq[t])) + 1.0 for t in terms}
    body_matches = [terms.intersection(card.get("_body_terms", frozenset())) for card, _ in counted]
    body_freq = Counter(t for matched in body_matches for t in matched)
    # A word common in metadata must not become a stronger signal merely by being rare in bodies.
    body_idf = {t: min(idf[t], math.log((1 + total) / (1 + body_freq[t])) + 1.0) for t in terms}

    hits = []
    for (card, tf), matched in zip(counted, body_matches):
        score = sum(idf[t] * (1.0 + math.log(tf[t])) for t in terms if t in tf)
        # For the same word, even a single metadata occurrence outweighs its body contribution.
        score += 0.5 * sum(body_idf[t] for t in sorted(matched) if t not in tf)
        if score > 0:
            hits.append((score, card))
    return hits
