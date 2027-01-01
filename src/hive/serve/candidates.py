"""Build the broad, deterministic candidate union the semantic layer judges.

The model can rank only the candidates it receives, and it must never be handed the whole
corpus (the bounded request window, the request budget). So retrieval RECALL is code's job:
this module unions several cheap, deterministic arms so the right card is *reachable* without
anyone claiming to know in advance which card is right - the resolution of the apparent
chicken-and-egg problem. Ranking/precision over this union is the semantic layer's job; when
that layer is off, the keyword arm alone is exactly what `find_concepts` returns today.

Every arm here is deterministic. The only arm that depends on the semantic layer is the
facet-bucket arm, and only for its *input* (the query's facet labels from a Choice); when
those are absent the arm is simply skipped and the union keeps its other arms, so recall
never depends on the model being reachable.
"""
from __future__ import annotations

from datetime import UTC, date, datetime

from hive.core.corpus import CLIENT_SCOPED_TYPES
from hive.gen.exact_index import extract_exact_identifiers
from hive.serve.ranking import score_cards
from hive.serve.records import propagate_record_exact_ids
from hive.serve.resolver import out_of_client_scope
from hive.serve.search_index import SearchIndex


def parse_day(value: object) -> date:
    """Accept YYYY-MM-DD, including YAML's unquoted date representation."""
    if type(value) is date:
        return value
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
            if day.isoformat() == value:
                return day
        except ValueError:
            pass
    raise ValueError("expected a calendar date in YYYY-MM-DD form")


def optional_day(value: object) -> date | None:
    return None if value in (None, "") else parse_day(value)


NOT_CURRENT_STATUSES = frozenset({"draft", "pending"})
ENDED_STATUSES = frozenset({"superseded", "retired"})


def _note_exclusion(card: dict, day: date) -> str | None:
    status = card.get("status")
    if status is not None and not isinstance(status, str):
        return "invalid_status"
    if status in NOT_CURRENT_STATUSES:
        return "not_approved"
    try:
        since = optional_day(card.get("since"))
        until = optional_day(card.get("until"))
    except ValueError:
        return "invalid_date"  # never treat an unreadable bound as an open interval
    if since is not None and since > day:
        return "not_yet_effective"
    if status in ENDED_STATUSES and until is None:
        return "missing_end_date"
    if until is not None and day >= until:
        return "ended"
    return None


def in_search_scope(card: dict, client=None, product=None) -> bool:
    """Shared concepts plus memory and issues from the selected structural client."""
    if product is not None and card.get("product") != product:
        return False
    kind = card.get("type")
    return kind == "concept" or (kind in CLIENT_SCOPED_TYPES
                                 and not out_of_client_scope(card, client))


def search_candidates(index: list[dict], *, product=None, client=None,
                      as_of: date | None = None,
                      excluded: list[tuple[dict, str]] | None = None) -> list[dict]:
    day = as_of or datetime.now(UTC).date()
    candidates = []
    for card in index:
        if not in_search_scope(card, client, product):
            continue  # even exclusion evidence must stay inside the selected scope
        reason = None if card.get("type") == "concept" else _note_exclusion(card, day)
        if reason is None:
            candidates.append(card)
        elif excluded is not None:
            excluded.append((card, reason))
    return candidates


def rank_search(query: str, candidates: list[dict], limit: int) -> list[dict]:
    """Rank by keyword score; between equal scores, the newer project note comes first."""
    def recency(card: dict) -> int:
        since = optional_day(card.get("since")) if card.get("type") in CLIENT_SCOPED_TYPES else None
        return since.toordinal() if since is not None else 0

    hits = score_cards(query, candidates)
    hits.sort(key=lambda sc: (-sc[0], -recency(sc[1]), sc[1].get("id") or ""))
    return [card for _, card in hits[:limit]]


def _values(raw) -> set[str]:
    if isinstance(raw, str):
        return {raw}
    if isinstance(raw, list):
        return {item for item in raw if isinstance(item, str)}
    return set()


def _facets_overlap(card_facets, query_facets) -> bool:
    """True when the card and the query share at least one value on the same facet dimension.
    Both are mappings of dimension -> value or list of values, drawn from the same closed
    taxonomy, so this is a plain set intersection - no model call at match time."""
    if not isinstance(card_facets, dict) or not isinstance(query_facets, dict):
        return False
    return any(_values(card_facets.get(dim)) & _values(vals) for dim, vals in query_facets.items())


def build_union(index: list[dict], query: str, *, product=None, client=None,
                query_facets: dict | None = None, keyword_limit: int = 40,
                max_candidates: int = 60, as_of: date | None = None,
                records_dir=None, clients_dir=None,
                prebuilt: SearchIndex | None = None) -> list[dict]:
    """The deterministic candidate union for `query`, best-recall first, capped.

    Order is deliberate and is the fallback ranking when the semantic layer is off or
    degrades: keyword hits first (BM25F + exact-identifier index, tags/facets included,
    with optional cited-record exact-ID propagation), then any facet-bucket matches the
    query's Choice labels pulled in, then related-graph neighbours of the keyword hits.
    Dedup is by id; the cap is arithmetic and stays in code."""
    scoped = search_candidates(index, client=client, product=product, as_of=as_of)
    if (records_dir or (client is not None and clients_dir)) and (
            asked := extract_exact_identifiers(query)):
        scoped = propagate_record_exact_ids(scoped, records_dir, clients_dir, client=client,
                                            asked=asked, prebuilt=prebuilt)
    keyword_hits = rank_search(query, scoped, keyword_limit)

    union: list[dict] = list(keyword_hits)
    seen = {c["id"] for c in union}

    # facet-bucket arm: cards in the same taxonomy bucket as the query, even with no shared
    # words. Skipped entirely when the query has no facet labels (semantic layer off/uncertain).
    if query_facets:
        for card in scoped:
            if card["id"] not in seen and _facets_overlap(card.get("facets"), query_facets):
                union.append(card)
                seen.add(card["id"])

    # related-graph arm: neighbours of the keyword hits, so a card linked from a match is
    # reachable even when its own text does not rank. Scope already filtered `scoped`.
    # The cross-regime guard mirrors resolve's auto-expansion rule (resolver.resolve): a link
    # between two cards that both declare a regime, and different ones, is not auto-followed -
    # only an explicit `resolve(id)` crosses regimes. Keeping the union consistent with resolve
    # means the model never promotes a cross-regime neighbour the bundle assembler would then
    # refuse.
    by_id = {c["id"]: c for c in scoped}
    for hit in keyword_hits:
        hit_regime = hit.get("regime")
        for rid in hit.get("related") or []:
            if rid not in by_id or rid in seen:
                continue
            neighbour = by_id[rid]
            n_regime = neighbour.get("regime")
            if hit_regime and n_regime and hit_regime != n_regime:
                continue  # cross-regime auto-expansion guard, as in resolve
            union.append(neighbour)
            seen.add(rid)

    return union[:max_candidates]
