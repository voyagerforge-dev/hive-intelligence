"""Transport-agnostic read tools over the OKF resolver."""
from __future__ import annotations

import logging
from copy import deepcopy
from datetime import date
from pathlib import Path

from hive.gen.exact_index import extract_exact_identifiers
from hive.serve.assets import available_card_assets, format_available_assets_notice
from hive.serve.candidates import (
    build_union,
    rank_search,
    search_candidates,
)
from hive.serve.lifecycle import (
    ended_notice,
    has_ended,
    is_dated,
    optional_day,
    parse_day,
    superseded_ids,
    today,
)
from hive.serve.ranking import matching_words, tokenize
from hive.serve.record_bridge import (
    available_card_records,
    format_available_records_notice,
)
from hive.serve.records import propagate_record_exact_ids
from hive.serve.resolver import (
    browse_metadata,
    client_of_id,
    clients_base,
    get_card,
    load_index,
    out_of_client_scope,
    parse_frontmatter,
    readable_header,
    resolve,
)
from hive.serve.search_index import SearchIndex, load_cards

logger = logging.getLogger(__name__)

_LEAN_FIELDS = ("id", "title", "product", "type", "regime", "version",
                "client", "corrects", "status")


def list_concepts(concepts_dir, clients_dir=None, client=None, product=None, *,
                  prebuilt: SearchIndex | None = None) -> list[dict]:
    out = []
    day = today()
    for c in load_cards(concepts_dir, clients_dir, prebuilt):
        if c.get("type") == "correction":
            continue
        # Client-scoped cards (memory, distilled issues) surface only for their own
        # client, so a general concept listing is never diluted by them.
        if out_of_client_scope(c, client):
            continue
        if product is not None and c.get("product") != product:
            continue
        if has_ended(c, day):
            continue
        # Lean rows only, and null keys omitted. The description is what balloons this
        # (on a large corpus it takes the listing over the client token cap), and the
        # always-null facets add to it. A concept card keeps just id/title/product/type.
        # Use find_concepts for a topic search that returns descriptions for the matched set.
        out.append({k: c.get(k) for k in _LEAN_FIELDS if c.get(k) is not None})
    return out


def _day_text(value: object) -> str | None:
    try:
        day = optional_day(value)
    except ValueError:
        return None
    return day.isoformat() if day else None


def _hit_row(c: dict) -> dict:
    return {"id": c.get("id"), "title": c.get("title"), "product": c.get("product"),
            "description": c.get("description"), "since": _day_text(c.get("since")),
            "until": _day_text(c.get("until")) if is_dated(c) else None,
            "status": c.get("status")}


def find_concepts(concepts_dir, query, clients_dir=None, product=None, limit=20,
                  client=None, semantic=None, as_of: str | None = None,
                  records_dir=None, *,
                  prebuilt: SearchIndex | None = None) -> list[dict] | dict:
    """Rank topic matches without sending the whole catalogue to the agent.

    Project notes use their scope, state and effective dates to decide eligibility, and a shared
    concept that is replaced or retired uses its state and dates too. `as_of` is an optional
    YYYY-MM-DD string; omitting it means the current UTC day.

    Descriptions let the caller choose which ids to resolve. The public search contract
    is in docs/reference/hive-serve.md#search; scoring details live in ranking.py. When
    `records_dir` (or client records under `clients_dir`) is configured, exact identifiers
    from cited source records propagate onto their owning cards under strict client
    isolation (shared cards never receive client record identifiers).

    `semantic` is the optional System One semantic layer (`SemanticLayer`, or None). Its
    presence decides both behaviour AND return shape:

    * **Keyless** (semantic None, no TypeSafe key): returns a bare `list[dict]` of hits, exactly
      as it always has - BM25F + exact-identifier ranking over metadata, cached body terms
      and cited-record exact identifiers of the scoped, product-filtered candidates.
    * **Semantic enabled**: returns a dict `{"hits": [...], "ranking": ..., "reason": ...}`.
      Code first builds a broad deterministic candidate union (so recall does not depend on
      the model), then the layer reorders it and reports whether the model actually ranked
      (`ranking == "jev"`, the historical wire label; the `reason` names the model) or the read
      degraded to the deterministic union order (`"deterministic_fallback"`) - an honest,
      caller-readable label so a fallback is never mistaken for a model ranking.
    """
    day = parse_day(as_of) if as_of is not None else None
    index = load_cards(concepts_dir, clients_dir, prebuilt, query)
    if semantic is not None and getattr(semantic, "enabled", False):
        query_facets = semantic.route_facets(query)
        union = build_union(index, query, product=product, client=client, as_of=day,
                            query_facets=query_facets, keyword_limit=semantic.keyword_limit,
                            max_candidates=semantic.max_candidates,
                            records_dir=records_dir, clients_dir=clients_dir,
                            prebuilt=prebuilt)
        result = semantic.select_relevant(query, union)
        return {"hits": [_hit_row(c) for c in result.hits[:limit]],
                "ranking": result.ranking, "reason": result.reason}
    hits, _ = _keyword_search(index, query, product, client, day, limit,
                              records_dir=records_dir, clients_dir=clients_dir,
                              prebuilt=prebuilt)
    return [_hit_row(c) for c in hits]


def _keyword_search(index: list[dict], query: str, product, client, day: date | None, limit: int,
                    *, excluded: list[tuple[dict, str]] | None = None,
                    records_dir=None, clients_dir=None,
                    prebuilt: SearchIndex | None = None) -> tuple[list[dict], list[dict]]:
    candidates = search_candidates(index, product=product, client=client, as_of=day, excluded=excluded)
    if (records_dir or (client is not None and clients_dir)) and (
            asked := extract_exact_identifiers(query)):
        candidates = propagate_record_exact_ids(candidates, records_dir, clients_dir,
                                                client=client, asked=asked, prebuilt=prebuilt)
    return rank_search(query, candidates, limit), candidates


def _browse_roots(concepts_dir, clients_dir, client) -> tuple[Path, Path | None]:
    if concepts_dir is None or not str(concepts_dir).strip() or not Path(concepts_dir).is_dir():
        raise ValueError("CONCEPTS_DIR must name an existing directory")
    clients = clients_base(clients_dir) if client is not None else None
    if clients is not None and not clients.is_dir():
        raise ValueError("CLIENTS_DIR must name an existing directory or be empty")
    return Path(concepts_dir), clients


def find_concepts_with_reasons(concepts_dir, query: str, clients_dir=None, *,
                               product=None, limit: int = 20, client=None,
                               as_of: str | None = None, records_dir=None) -> dict:
    """Explain the same deterministic search used by the connector, with no model calls."""
    day = parse_day(as_of) if as_of is not None else None
    excluded: list[tuple[dict, str]] = []
    concepts, clients = _browse_roots(concepts_dir, clients_dir, client)
    hits, candidates = _keyword_search(load_index(concepts, clients), query, product, client, day,
                                       limit, excluded=excluded,
                                       records_dir=records_dir, clients_dir=clients)
    terms = set(tokenize(query))
    exact_query = extract_exact_identifiers(query)
    replacements: dict[str, list[str]] = {}
    for card in candidates:
        for old in superseded_ids(card):
            replacements.setdefault(old, []).append(card["id"])

    return {
        "hits": [_hit_row(card) for card in hits],
        "reasons": {card["id"]: {
            "matched_words": matching_words(terms, card, query_exact=exact_query),
            "client": card.get("client"),
        } for card in hits},
        "excluded": [{**_hit_row(card), "reason": reason, "matched_words": words,
                      "superseded_by": replacements.get(card["id"], [])}
                     for card, reason in excluded
                     if (words := matching_words(terms, card, query_exact=exact_query))],
    }


def _is_alias(root: Path, rel_id: str) -> bool:
    path = root / f"{rel_id}.md"
    return path.resolve() != path


def list_cards(concepts_dir, clients_dir=None, *, client: str | None = None,
               kind: str | None = None, after: str | None = None, limit: int = 100) -> dict:
    """Browse one structural layer, including historical cards. Page by card id.

    The lean index supplies concepts, corrections and project notes; database objects
    are discovered by path but only the requested page is read from disk.
    """
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    base, clients = _browse_roots(concepts_dir, clients_dir, client)
    base = base.resolve()
    root, prefix = (clients.resolve(), "clients/") if clients is not None else (base, "")
    rows = {card["id"]: card for card in load_index(base, clients)
            if card.get("client") == client and (kind is None or card["type"] == kind)
            and (after is None or card["id"] > after)
            and (client is not None or not card["id"].startswith("clients/"))}
    objects: dict[str, Path] = {}
    if client is None and kind in (None, "dbobject"):
        for tier in base.glob("*/db"):
            for path in tier.rglob("*.md"):
                if path.name in ("index.md", "log.md") or not path.is_file():
                    continue
                cid = path.relative_to(base).with_suffix("").as_posix()
                if not cid.startswith("clients/") and (after is None or cid > after):
                    objects[cid] = path

    ids = []
    for cid in sorted(rows.keys() | objects.keys()):
        if not _is_alias(root, cid.removeprefix(prefix)):
            ids.append(cid)
            if len(ids) > limit:
                break
    page = []
    for cid in ids[:limit]:
        card = rows.get(cid)
        if card is None:
            fm = readable_header(objects[cid]) or {}
            card = {**fm, **browse_metadata(fm), "id": cid, "type": "dbobject", "client": None}
        page.append({"id": cid, "title": card.get("title", cid), "type": card["type"],
                     "client": client, "product": card.get("product"), "status": card.get("status"),
                     "since": _day_text(card.get("since")), "until": _day_text(card.get("until")),
                     "timestamp": _day_text(card.get("timestamp")), "sources": deepcopy(card["sources"])})
    return {"cards": page, "next_after": ids[limit - 1] if len(ids) > limit else None}


def no_card(card_id: str) -> str:
    """The answer for a card that is not there, and for one the caller may not read."""
    return f"No card found with id '{card_id}'."


def get_card_text(
    concepts_dir,
    card_id: str,
    clients_dir=None,
    *,
    assets_dir=None,
    records_dir=None,
    prebuilt: SearchIndex | None = None,
) -> str:
    text = find_card_text(concepts_dir, card_id, clients_dir, assets_dir=assets_dir,
                          records_dir=records_dir, prebuilt=prebuilt)
    return no_card(card_id) if text is None else text


def find_card_text(
    concepts_dir,
    card_id: str,
    clients_dir=None,
    *,
    assets_dir=None,
    records_dir=None,
    prebuilt: SearchIndex | None = None,
) -> str | None:
    """The card's text with its notices, or None when there is no such card.

    One read decides both, so a card whose file goes away meanwhile is either given or not there.
    """
    text = get_card(concepts_dir, card_id, clients_dir)
    if text is None:
        return None
    card_client = client_of_id(card_id)
    want_assets = bool(assets_dir)
    want_records = bool(records_dir or (card_client is not None and clients_dir))
    try:
        frontmatter = parse_frontmatter(text)
    except Exception:  # notices are optional and must never cost the caller the card text
        logger.warning("could not parse frontmatter for card %r notices", card_id, exc_info=True)
        return text
    notices: list[str] = []
    day = today()
    if has_ended(frontmatter, day):
        try:
            index = load_cards(concepts_dir, clients_dir, prebuilt)
            notices.append(ended_notice(frontmatter, index, card_id, day))
        except Exception:  # a corpus that cannot be read must not cost the caller this card's text
            logger.warning("could not look up what replaced card %r", card_id, exc_info=True)
    if want_assets:
        try:
            available = available_card_assets(assets_dir, frontmatter, client=card_client)
        except Exception:  # the notice is optional and must never cost the caller the card text
            logger.warning("no visual asset notice for card %r", card_id, exc_info=True)
        else:
            if available:
                notices.append(format_available_assets_notice(available))
    if want_records:
        try:
            summaries = available_card_records(
                records_dir, clients_dir, frontmatter, client=card_client
            )
        except Exception:  # the notice is optional and must never cost the caller the card text
            logger.warning("no source record notice for card %r", card_id, exc_info=True)
        else:
            if summaries:
                notice = format_available_records_notice(summaries, card_id=card_id)
                if notice:
                    notices.append(notice)
    if not notices:
        return text
    return f"{text.rstrip('\r\n')}\n\n" + "\n\n".join(notices) + "\n"


def resolve_cards(concepts_dir, ids, depth: int = 1, max_cards: int = 8, max_chars: int | None = None,
                  clients_dir=None, client=None, *, include_reasons: bool = False,
                  query: str | None = None, prebuilt: SearchIndex | None = None) -> dict:
    links: dict[str, dict] | None = {} if include_reasons else None
    resolved = resolve(concepts_dir, list(ids), depth=depth, max_cards=max_cards, max_chars=max_chars,
                       clients_dir=clients_dir, client=client, link_reasons=links, query=query,
                       index=load_cards(concepts_dir, clients_dir, prebuilt))
    result = {key: resolved[key] for key in ("card_ids", "bundle", "dropped", "corrections")}
    if links is not None:
        result["links"] = {cid: links[cid] for cid in resolved["card_ids"] if cid in links}
    return result
