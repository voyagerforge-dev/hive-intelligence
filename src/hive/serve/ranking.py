"""BM25F + exact-identifier ranking for `find_concepts`, the LLM-free concept-search door.

Scores candidate concept cards with BM25F across metadata (`title`, `id`, `tags`/`facets`,
`description`) and cached body term frequencies, combined with exact-identifier matching over
both card-own technical identifiers and identifiers of the source records a card cites.

Still deliberately absent: embeddings, a network call, any ML dependency, and any
persistent state. Document frequencies are computed per call from the scoped candidate
cards the caller passes in, so a product- or client-filtered search weights terms against
that exact collection.

Each field saturates term frequency and normalizes by its own length, and a field with a
higher weight contributes more per match. Saturation bounds what repetition inside one field
can add, but length normalization applies to every field, so a long description can score
below a short body that repeats the word: metadata is weighted above the body, not guaranteed
to outrank it. Document frequency is counted once per card across all fields. Exact technical
identifiers (for example `ERR::1010`, `service.buffered.scan.depth`, `SVC_EXPORT_PRINT`,
`CLEAROBSORTLOCATION`, `/api/v1/params/save`, `OrderDocumentPreProcessor`, and
colon-delimited hook paths) are routed to their owning cards through the cached
`hive.gen.exact_index.ExactIdentifierIndex` lookups, by strict normalized equality.

`find_db_objects` is not on this scorer: its rows are schema object names rather than
prose, so reaching one by a fragment of a half-remembered name (`alloc` finding
`ALLOCATION`) stays in `hive.serve.dbobjects`.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Mapping

from hive.gen.exact_index import extract_exact_identifiers

# Any letter or digit, in any script: `[^\W_]` is `\w` without the underscore, so an
# underscore keeps separating words (`SALES_ALLOC` is two terms) while CJK, Cyrillic, Greek
# and accented Latin stop being discarded. An ASCII-only class silently made concept search
# return nothing at all for a corpus not written in the Latin alphabet.
_WORD = re.compile(r"[^\W_]+")

# BM25F field weights and length-normalization parameters. Saturation bounds a body match
# below `W_BODY * (BM25_K1 + 1)` (= 1.10) before idf; a long metadata field is length-normalized
# down, so metadata outranks the body by weight and not by an absolute guarantee.
BM25_K1 = 1.2
W_TITLE = 3.0
W_ID = 2.5
W_TAGS = 2.0
W_DESC = 1.5
W_BODY = 0.5
B_TITLE = 0.5
B_ID = 0.5
B_TAGS = 0.5
B_DESC = 0.5
B_BODY = 0.75

# Exact-identifier boosts (multiplied by smoothed exact-token IDF). Direct card mentions
# outrank identifiers propagated from cited source records, and both strongly outrank
# generic prose overlap.
W_EXACT_OWN = 8.0
W_EXACT_PROPAGATED = 6.0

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


def _body_counter(card: dict) -> tuple[Mapping[str, int], int]:
    """Return `(term_counts, total_length)` for a card's cached body term frequencies."""
    body_tf = card.get("_body_tf")
    if isinstance(body_tf, Mapping):
        return body_tf, int(card.get("_body_len", sum(body_tf.values())))
    body_terms = card.get("_body_terms")
    if body_terms:
        counts = {t: 1 for t in body_terms}
        return counts, len(counts)
    return {}, 0


def exact_matches(card: dict, exact_query: frozenset[str] | set[str],
                  owners: dict[tuple[int, str], frozenset[str]]) -> tuple[frozenset[str], frozenset[str]]:
    """Which of `exact_query` the card holds itself, and which only a record it cites holds.

    Both come from the exact-identifier indexes cached beside the card index (`_exact_index`, one
    per `load_index` entry) and beside the records (`_record_indexes`, one per records cache entry,
    attached by `propagate_record_exact_ids` to a card with `_cited_records`), so a lookup costs the
    identifier and not the corpus. `owners` memoizes one lookup for the whole query."""
    def owned_by(index, token: str) -> frozenset[str]:
        key = (id(index), token)
        found = owners.get(key)
        if found is None:
            found = owners[key] = index.lookup(token)
        return found

    own_index = card.get("_exact_index")
    cid = str(card.get("id") or "")
    own = frozenset(t for t in exact_query
                    if own_index is not None and cid in owned_by(own_index, t))
    cited = card.get("_cited_records")
    if not cited or "_record_indexes" not in card:
        return own, frozenset()
    cited_by = frozenset(t for t in exact_query
                         if any(not cited.isdisjoint(owned_by(index, t))
                                for index in card["_record_indexes"]))
    return own, cited_by - own


def matching_words(query_terms: set[str], card: dict, query_exact: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """The distinct query words (and matched exact identifiers) that contribute to this card's score."""
    searchable = set(_card_tokens(card)) | set(card.get("_body_terms", frozenset()))
    matched = query_terms.intersection(searchable)
    if query_exact:
        own, cited_by = exact_matches(card, query_exact, {})
        matched = matched | own | cited_by
    return sorted(matched)


def _bm25_tf(tf: int, field_len: int, avg_len: float, b: float) -> float:
    if tf <= 0 or avg_len <= 0.0:
        return 0.0
    norm = 1.0 - b + b * (field_len / avg_len)
    return (tf * (BM25_K1 + 1.0)) / (tf + BM25_K1 * norm)


def _avg_nonempty(lengths: list[int]) -> float:
    total = sum(lengths)
    count = sum(1 for n in lengths if n > 0)
    return (total / count) if count > 0 else 0.0


def score_cards(query: str, cards: list[dict]) -> list[tuple[float, dict]]:
    """Every card that matches `query`, with its BM25F + exact-ID score, in the order given.

    Metadata uses `title`, `id`, `tags`/`facets` and `description` with distinct BM25F
    field weights. Cached body term frequencies contribute with the lowest field weight.
    Exact technical identifiers (on the card itself or propagated from cited source records)
    add a boost per matched identifier, weighted by its smoothed idf over the scoped cards.

    The caller orders the result: `hive.serve.candidates.rank_search` sorts by score and
    breaks ties deterministically.

    A query of only stopwords (or only punctuation) has no terms and no exact identifiers,
    so the result is empty rather than the whole collection.
    """
    terms = set(tokenize(query))
    exact_query = extract_exact_identifiers(query)
    if not terms and not exact_query:
        return []

    total = len(cards)
    if not total:
        return []

    # Prepare per-field token counters for each candidate card.
    fields: list[tuple[dict, Counter[str], int, Counter[str], int, Counter[str], int, Counter[str], int, Mapping[str, int], int]] = []
    title_lens: list[int] = []
    id_lens: list[int] = []
    tag_lens: list[int] = []
    desc_lens: list[int] = []
    body_lens: list[int] = []
    doc_freq: Counter[str] = Counter()

    for card in cards:
        t_toks = tokenize(card.get("title"))
        i_toks = tokenize(card.get("id"))
        g_toks = tokenize(" ".join(_facet_terms(card)))
        d_toks = tokenize(card.get("description"))
        t_tf, i_tf, g_tf, d_tf = Counter(t_toks), Counter(i_toks), Counter(g_toks), Counter(d_toks)
        b_tf, b_len = _body_counter(card)

        t_len, i_len, g_len, d_len = len(t_toks), len(i_toks), len(g_toks), len(d_toks)
        title_lens.append(t_len)
        id_lens.append(i_len)
        tag_lens.append(g_len)
        desc_lens.append(d_len)
        body_lens.append(b_len)

        fields.append((card, t_tf, t_len, i_tf, i_len, g_tf, g_len, d_tf, d_len, b_tf, b_len))
        if terms:
            doc_freq.update(
                t for t in terms
                if (t in t_tf or t in i_tf or t in g_tf or t in d_tf or t in b_tf)
            )

    avg_title = _avg_nonempty(title_lens)
    avg_id = _avg_nonempty(id_lens)
    avg_tag = _avg_nonempty(tag_lens)
    avg_desc = _avg_nonempty(desc_lens)
    avg_body = _avg_nonempty(body_lens)

    # Corpus-wide smoothed IDF across all fields prevents a word common in metadata from
    # gaining an artificially high body IDF.
    idf = {t: math.log((1.0 + total) / (1.0 + doc_freq[t])) + 1.0 for t in terms}

    owners: dict[tuple[int, str], frozenset[str]] = {}
    own_matches: dict[str, frozenset[str]] = {}
    prop_matches: dict[str, frozenset[str]] = {}
    exact_idf: dict[str, float] = {}
    if exact_query:
        exact_df: Counter[str] = Counter()
        for card in cards:
            cid = str(card.get("id") or "")
            own, cited_by = exact_matches(card, exact_query, owners)
            if own:
                own_matches[cid] = own
            if cited_by:
                prop_matches[cid] = cited_by
            exact_df.update(own | cited_by)
        for tok in exact_query:
            exact_idf[tok] = math.log((1.0 + total) / (1.0 + exact_df[tok])) + 1.0

    hits: list[tuple[float, dict]] = []
    for card, t_tf, t_len, i_tf, i_len, g_tf, g_len, d_tf, d_len, b_tf, b_len in fields:
        score = 0.0
        for t in terms:
            term_score = (
                W_TITLE * _bm25_tf(t_tf.get(t, 0), t_len, avg_title, B_TITLE)
                + W_ID * _bm25_tf(i_tf.get(t, 0), i_len, avg_id, B_ID)
                + W_TAGS * _bm25_tf(g_tf.get(t, 0), g_len, avg_tag, B_TAGS)
                + W_DESC * _bm25_tf(d_tf.get(t, 0), d_len, avg_desc, B_DESC)
                + W_BODY * _bm25_tf(b_tf.get(t, 0), b_len, avg_body, B_BODY)
            )
            if term_score > 0.0:
                score += idf[t] * term_score

        if exact_query:
            cid = str(card.get("id") or "")
            matched_own = own_matches.get(cid, frozenset())
            matched_prop = prop_matches.get(cid, frozenset()) - matched_own
            for tok in matched_own:
                score += W_EXACT_OWN * exact_idf[tok]
            for tok in matched_prop:
                score += W_EXACT_PROPAGATED * exact_idf[tok]

        if score > 0.0:
            hits.append((score, card))
    return hits
