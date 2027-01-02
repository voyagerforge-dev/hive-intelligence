"""No-RAG retrieval over an OKF bundle: index + direct load + cross-link traversal."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from types import MappingProxyType
from typing import NamedTuple

from hive.core.corpus import (
    CLIENT_SCOPED_TYPES,
    UNREADABLE,
    client_card_type,
    split_card,
    unreadable_reason,
    within,
)
from hive.gen.exact_index import ExactIdentifierIndex, extract_exact_identifiers
from hive.gen.links import LINK_KIND_SET, extract_link_targets, extract_typed_links
from hive.gen.records import RECORD, parse_id
from hive.gen.records import TEXT as RECORD_TEXT
from hive.serve import lifecycle
from hive.serve.ranking import STOPWORDS, tokenize

logger = logging.getLogger(__name__)

_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")

def _rich_tokens(text: str) -> set[str]:
    """Tokenize text with camelCase and PascalCase identifier splitting."""
    toks = set(tokenize(text or ""))
    for word in re.findall(r"[A-Za-z0-9]+", text or ""):
        if not word.islower() and not word.isdigit():
            for part in _CAMEL.findall(word):
                low = part.lower()
                if len(low) > 1 and low not in STOPWORDS:
                    toks.add(low)
    return toks


def parse_frontmatter(text: str) -> dict:
    return split_card(text)[0]


def readable_header(path: Path) -> dict | None:
    """The frontmatter of the card at `path`, or None when it cannot be read."""
    try:
        return parse_frontmatter(path.read_text())
    except UNREADABLE:
        return None


def _budget_chars(card_text: str) -> int:
    """Character count applied to ``max_chars``, excluding ``links[].source`` provenance quotes."""
    try:
        links = parse_frontmatter(card_text).get("links")
    except UNREADABLE:
        return len(card_text)
    if not isinstance(links, list):
        return len(card_text)
    return len(card_text) - sum(
        len(entry["source"])
        for entry in links
        if isinstance(entry, dict) and isinstance(entry.get("source"), str)
    )


def client_of_id(card_id: str):
    """Client scope of a card, derived structurally from its id path (matches load_index):
    clients/<client>/... -> <client>; any other id -> None (core)."""
    if card_id.startswith("clients/"):
        parts = card_id.split("/")
        if len(parts) >= 2:
            return parts[1]
    return None


def out_of_client_scope(card: dict, client) -> bool:
    """True when an indexed card falls outside the selected client retrieval context."""
    return (card.get("type") in CLIENT_SCOPED_TYPES
            and (client is None or card.get("client") != client))


def clients_base(clients_dir):
    """The client-memory tree, or None when client memory is off.

    Empty means disabled, everywhere, which is what the docs and `.env.example` promise.
    Only `None` used to mean that: an empty string is not None, and `Path("")` is
    `Path(".")`, which exists - so an unset CLIENTS_DIR that reached pathlib scanned the
    working directory for `<name>/memory/*.md` and answered `clients/...` card ids out of
    it. Every caller converges here, so the coercion belongs here rather than at each door.
    """
    if clients_dir is None:
        return None
    given = str(clients_dir).strip()
    return Path(given).expanduser() if given else None


def _is_record_text(p: Path) -> bool:
    """The text of a record. It is not a card: only `get_record` reads it, with its client rule."""
    return p.name == RECORD_TEXT and (p.parent / RECORD).is_file()


def card_path(concepts_dir, card_id, clients_dir=None):
    """Map a card id to its file. `clients/…` ids resolve under clients_dir, all others
    under concepts_dir. Returns None if the file is missing, the path escapes its base or the
    file is the text of a record."""
    clients = clients_base(clients_dir)
    if ".." in card_id.split("/"):
        return None
    if clients is not None and card_id.startswith("clients/"):
        base = clients.resolve()
        p = (base / f"{card_id[len('clients/'):]}.md").resolve()
    else:
        base = Path(concepts_dir).resolve()
        p = (base / f"{card_id}.md").resolve()
    if base != p and base not in p.parents:
        return None
    return p if p.exists() and not _is_record_text(p) else None


# A per-tree index cache. load_index walks the corpus and `yaml.safe_load`s every card's
# frontmatter on a cache miss, and a single serving turn pays for it more than once
# (find_concepts, then resolve for corrections), which is slow on a large corpus. The cache
# keeps the parsed index and re-parses only when the tree actually changes. The whole point
# is to skip the parse, so freshness is decided by a stat-only fingerprint (see
# `_tree_fingerprint`), never by re-reading. Building is single-flight via `_INDEX_CACHE_LOCK`,
# so concurrent cold readers (including the startup warm thread) parse once. This is mechanical
# memoization - the kind of thing that stays in code and never becomes a model call.
_INDEX_CACHE_LOCK = threading.Lock()
_INDEX_CACHE: dict[tuple[str, str], tuple[str, list[dict]]] = {}


def _fingerprint_md_entries(base: Path, *, prune_db_dirs: bool) -> list[tuple[str, int, int]]:
    """Stat every ``*.md`` under ``base``. When ``prune_db_dirs`` is true, directories named
    ``db`` are not descended into - matching the lean index, which never reads
    ``concepts/<product>/db/**``. Prune at walk time; do not list db files and filter them
    after, or a large db tier slows every cache-hit turn.

    Client trees pass ``prune_db_dirs=False`` so a path such as
    ``clients/<client>/memory/db/*.md`` (which ``load_index`` can still serve) stays in the
    digest."""
    entries: list[tuple[str, int, int]] = []
    if not base.exists():
        return entries
    # os.walk so we can prune dirnames in place; Path.rglob cannot skip a subtree cheaply.
    for dirpath, dirnames, filenames in os.walk(base, followlinks=False):
        if prune_db_dirs:
            dirnames[:] = [d for d in dirnames if d != "db"]
        for name in filenames:
            if not name.endswith(".md"):
                continue
            p = Path(dirpath, name)
            st = p.stat()
            entries.append((str(p), st.st_mtime_ns, st.st_size))
    return entries


def _tree_fingerprint(concepts_dir, clients_dir) -> str:
    """A stat-only digest over the .md files the lean index cares about: each file's path,
    mtime_ns and size.

    Freshness is per file, not per tree. A digest over each file's own `(path, mtime_ns,
    size)` changes when any indexed file is added, removed, renamed, resized, or edited in a
    way that moves its mtime - including a same-size in-place edit of a card that is not the
    tree's newest, which an earlier `(count, max(mtime), total_size)` fingerprint missed
    because none of those three moved. The one edit no stat-only check can catch is a
    same-size edit that also restores the file's exact previous mtime; seeing that would mean
    re-reading every file, which is the parse this cache exists to skip.

    Concepts walk prunes ``db`` directories (the on-demand db-object tier `_load_index_uncached`
    never parses). Client trees are walked in full. ``index.md`` / ``log.md`` still contribute
    (over-invalidation is safe); only under-invalidation would serve a stale card."""
    entries = _fingerprint_md_entries(Path(concepts_dir), prune_db_dirs=True)
    cdir = clients_base(clients_dir)
    if cdir is not None:
        entries.extend(_fingerprint_md_entries(cdir, prune_db_dirs=False))
    h = hashlib.sha256()
    for path, mtime_ns, size in sorted(entries):
        h.update(f"{path}\0{mtime_ns}\0{size}\0".encode())
    return h.hexdigest()


def load_index(concepts_dir, clients_dir=None) -> list[dict]:
    """The lean card index, cached per tree and invalidated by content change.

    The returned rows are shallow copies, so a caller may reshape its own row (as
    list_concepts/find_concepts do) without touching the cache; treat the list values as
    read-only. Body search terms are immutable sets, not full texts or output fields.
    `_load_index_uncached` is the same builder without the cache, for callers
    that need a guaranteed fresh read."""
    key = (str(Path(concepts_dir)), str(clients_base(clients_dir)))
    fingerprint = _tree_fingerprint(concepts_dir, clients_dir)
    cached = _INDEX_CACHE.get(key)
    if cached is not None and cached[0] == fingerprint:
        return [dict(row) for row in cached[1]]
    with _INDEX_CACHE_LOCK:
        cached = _INDEX_CACHE.get(key)
        if cached is not None and cached[0] == fingerprint:
            return [dict(row) for row in cached[1]]
        index = _load_index_uncached(concepts_dir, clients_dir)
        _INDEX_CACHE[key] = (fingerprint, index)
    return [dict(row) for row in index]


def browse_metadata(fm: dict) -> dict:
    """Stored lifecycle and provenance; not used to infer scope or search eligibility."""
    return {"until": fm.get("until"), "timestamp": fm.get("timestamp"),
            "sources": fm.get("sources") or [], "supersedes": fm.get("supersedes") or []}


_RECORD_PART = r"[^/@#\s]+"
_VERSIONLESS_RECORD_ID = re.compile(
    rf"(?:{_RECORD_PART}/)*(?:doc|mapping|table|diagram)/{_RECORD_PART}"
)


def cited_record_ids(frontmatter) -> frozenset[str]:
    """The ids of the records a card's `sources:` cite, whether the citation names a version
    (`<ns>/<kind>/<name>@<version>[#<anchor>]`) or not (`<ns>/<kind>/<name>`). Sources that are
    no record (URLs, plain filenames, SQL paths) are ignored. A citation names a record, and
    serving reads the newest version of it."""
    if not isinstance(frontmatter, dict):
        return frozenset()
    sources = frontmatter.get("sources")
    if sources is None:
        return frozenset()
    found: set[str] = set()
    for item in sources if isinstance(sources, list) else [sources]:
        raw = item.get("ref") if isinstance(item, dict) else item
        stripped = raw.strip() if isinstance(raw, str) else ""
        if not stripped or "://" in stripped:
            continue
        parsed = parse_id(stripped)
        if parsed is not None:
            found.add(parsed.record)
            continue
        bare = stripped.split("#", 1)[0].strip()
        if _VERSIONLESS_RECORD_ID.fullmatch(bare):
            found.add(bare)
    return frozenset(found)


def _card_exact_ids(fm: dict, body: str) -> frozenset[str]:
    """Extract exact technical identifiers from a card's searchable metadata and body only.

    Excludes provenance frontmatter (`sources`, internal notes, etc.) so unsearchable
    annotations never leak into `find_concepts`.
    """
    parts: list[str] = [str(fm.get("title") or ""), str(fm.get("description") or "")]
    for tag in fm.get("tags") or []:
        if isinstance(tag, str):
            parts.append(tag)
    facets = fm.get("facets")
    if isinstance(facets, dict):
        for value in facets.values():
            if isinstance(value, str):
                parts.append(value)
            elif isinstance(value, list):
                parts.extend(item for item in value if isinstance(item, str))
    parts.append(body)
    return extract_exact_identifiers("\n".join(parts))


def _concept_md_paths(concepts_dir: Path) -> list[Path]:
    """Walk ``concepts_dir`` for ``*.md`` files, pruning ``db`` directories in place.

    Matches ``sorted(concepts_dir.rglob("*.md"))`` without descending into the on-demand
    ``concepts/<product>/db/**`` tier (or any nested ``db`` directory).
    """
    paths: list[Path] = []
    if not concepts_dir.exists():
        return paths
    for dirpath, dirnames, filenames in os.walk(concepts_dir, followlinks=False):
        dirnames[:] = [d for d in dirnames if d != "db"]
        for name in filenames:
            if name.endswith(".md"):
                paths.append(Path(dirpath, name))
    paths.sort()
    return paths


class CardFile(NamedTuple):
    """One file that the lean index holds a row for."""
    path: Path
    id: str
    # None for a shared concept card.
    client: str | None
    # The type of a client card; a concept card states its own.
    kind: str | None


def card_files(concepts_dir, clients_dir=None) -> Iterator[CardFile]:
    """The card files of the lean index, concept cards first, each tree sorted."""
    concepts_dir = Path(concepts_dir)
    concepts_root = concepts_dir.resolve()
    for p in _concept_md_paths(concepts_dir):
        if p.name in ("index.md", "log.md") or not within(p, concepts_root):
            continue
        if _is_record_text(p):
            continue
        yield CardFile(p, p.relative_to(concepts_dir).with_suffix("").as_posix(), None, None)
    cdir = clients_base(clients_dir)
    if cdir is not None and cdir.exists():
        clients_root = cdir.resolve()
        for p in sorted(cdir.rglob("*.md")):
            if p.name in ("index.md", "log.md") or not within(p, clients_root):
                continue
            rel = p.relative_to(cdir).with_suffix("")
            kind = client_card_type(rel.parts)
            if kind is None:
                continue  # <client>/memory/<slug>.md and <client>/issues/<slug>.md
            yield CardFile(p, "clients/" + rel.as_posix(), rel.parts[0], kind)


class UnreadableCard(NamedTuple):
    """A card that the lean index holds no row for, because its header cannot be read."""
    id: str
    client: str | None
    reason: str


def log_unreadable(card: UnreadableCard) -> None:
    logger.warning("card %s is left out of search, because its header cannot be read: %s",
                   card.id, card.reason)


# {the concepts or clients folder: {card id: reason}}, as its cards were last read. The health
# answer reads this alone, so that it never waits for a corpus to be parsed.
_UNREADABLE_CARDS: dict[str, dict[str, str]] = {}
# The index in memory and the prebuilt one each note cards under a lock of their own.
_UNREADABLE_LOCK = threading.Lock()


def note_unreadable(concepts_dir, clients_dir, found: Iterable[UnreadableCard]) -> None:
    """Keep the cards that a read of these folders left out. One is logged when it is new: both
    doors read the shared cards, and each read would otherwise name it again."""
    found = list(found)
    clients = clients_base(clients_dir)
    trees = [(str(Path(concepts_dir)), [card for card in found if card.client is None])]
    if clients is not None:
        trees.append((str(clients), [card for card in found if card.client is not None]))
    new: list[UnreadableCard] = []
    with _UNREADABLE_LOCK:
        for tree, cards in trees:
            before = _UNREADABLE_CARDS.get(tree, {})
            _UNREADABLE_CARDS[tree] = {card.id: card.reason for card in cards}
            new += [card for card in cards if before.get(card.id) != card.reason]
    for card in new:
        log_unreadable(card)


def unreadable_cards(concepts_dir, clients_dir=None) -> tuple[list[str], int]:
    """(ids of the shared cards, number of client cards) that the last read left out."""
    clients = clients_base(clients_dir)
    with _UNREADABLE_LOCK:
        return (sorted(_UNREADABLE_CARDS.get(str(Path(concepts_dir)), {})),
                0 if clients is None else len(_UNREADABLE_CARDS.get(str(clients), {})))


def _unsearchable(fm: dict) -> str | None:
    """Which value ranking cannot use, or None. One such value would stop the search of every card."""
    for name in ("title", "description"):
        if not isinstance(fm.get(name), str | None):
            return f"{name} is not text"
    return None if isinstance(fm.get("tags") or [], list | str | dict) else "tags is not a list"


def card_row(card: CardFile, text: str) -> tuple[dict, list[str], frozenset[str]]:
    """A card's metadata row, its body terms in reading order and its exact identifiers."""
    fm, body = split_card(text)
    if (flaw := _unsearchable(fm)) is not None:
        raise ValueError(flaw)
    # An id without "clients/" in front is the default title of a client card.
    title = fm.get("title", card.id if card.client is None else card.id.removeprefix("clients/"))
    row = {"id": card.id, "title": title,
           "_cited_records": cited_record_ids(fm),
           "description": fm.get("description", ""),
           "regime": fm.get("regime"),
           "type": fm.get("type", "concept") if card.client is None else card.kind,
           "version": fm.get("version"), "product": fm.get("product"),
           "client": card.client,
           # tags (a flat list, authored) and facets (a mapping, produced at
           # ingestion) carry a card's synonyms and applicability. Serving reads them
           # only through ranking, which indexes their terms so a paraphrase reaches
           # the card; they are otherwise inert here. Absent -> empty -> no effect.
           "tags": fm.get("tags") or [], "facets": fm.get("facets") or {},
           # related links (including typed `links:` targets), so the candidate union can
           # expand the graph from the index without a second file read; resolve still
           # owns the guarded, budgeted traversal that actually assembles a bundle.
           "related": extract_link_targets(fm),
           "corrects": fm.get("corrects"), "status": fm.get("status"),
           "since": fm.get("since"), **browse_metadata(fm)}
    if card.client is None:
        # An explicit, per-card egress attestation. The privacy projection sends a
        # card's text to TypeSafe ONLY when this is true; absent/false means "treat
        # as sensitive", so an un-attested corpus never leaves the machine.
        row["shareable"] = fm.get("shareable") is True
    return row, tokenize(body), _card_exact_ids(fm, body)


def read_row(card: CardFile) -> tuple[dict, list[str], frozenset[str]] | UnreadableCard:
    """What `card_row` makes of the file, or why it cannot be read."""
    try:
        return card_row(card, card.path.read_text())
    except UNREADABLE as error:
        return UnreadableCard(card.id, card.client, unreadable_reason(error))


def _load_index_uncached(concepts_dir, clients_dir=None) -> list[dict]:
    out: list[dict] = []
    unreadable: list[UnreadableCard] = []
    exact = ExactIdentifierIndex()
    for card in card_files(concepts_dir, clients_dir):
        read = read_row(card)
        if isinstance(read, UnreadableCard):
            unreadable.append(read)
            continue
        row, body_tokens, identifiers = read
        body_counts = Counter(body_tokens)
        exact.add(card.id, identifiers)
        out.append({**row,
                    "_body_terms": frozenset(body_counts),
                    "_body_tf": MappingProxyType(body_counts),
                    "_body_len": len(body_tokens),
                    "_exact_index": exact})
    note_unreadable(concepts_dir, clients_dir, unreadable)
    return out


def corrections_by_target(index: list[dict]) -> dict[str, list[str]]:
    """concept id -> active correction ids (type==correction, status==approved)."""
    out: dict[str, list[str]] = {}
    for c in index:
        target = c.get("corrects")
        if (c.get("type") == "correction" and c.get("status") == "approved"
                and isinstance(target, str) and target):
            out.setdefault(target, []).append(c["id"])
    return out


def get_card(concepts_dir, card_id: str, clients_dir=None) -> str | None:
    p = card_path(concepts_dir, card_id, clients_dir)
    try:
        return p.read_text() if p is not None else None
    except FileNotFoundError:  # removed since `card_path` found it
        return None


def resolve(concepts_dir, ids: list[str], *, depth: int = 1, max_cards: int = 8,
            max_chars: int | None = None, corrections: dict[str, list[str]] | None = None,
            clients_dir=None, client=None, link_reasons: dict[str, dict] | None = None,
            query: str | None = None, index: list[dict] | None = None) -> dict:
    """Load `ids` with the cards they link to and their corrections.

    A link to a replaced or retired card is not followed; one asked for by id is returned, and
    the bundle says what replaced it. A link to a card whose header cannot be read is not followed
    either, and one asked for by id is returned without what it links to. `index` is the rows of
    every card, read from the folders when absent.
    """
    day = lifecycle.today()

    def cpath(cid):
        return card_path(concepts_dir, cid, clients_dir)

    def cfm(cid):
        p = cpath(cid)
        return (readable_header(p) if p is not None else None) or {}

    def in_scope(cid):
        cl = client_of_id(cid)
        return cl is None or cl == client          # client-scoped cards only in their own scope

    q_toks = _rich_tokens(query) if query else set()
    selected: list[str] = []
    dropped: list[str] = []
    edge_info: dict[str, tuple[str, str]] = {}
    frontier = [i for i in ids if cpath(i) is not None and in_scope(i)]
    seen = set(frontier)
    level = 0
    while frontier:
        next_frontier: list[str] = []
        found: list[tuple[int, str, str, str]] = []
        for cid in frontier:
            if len(selected) >= max_cards:
                dropped.append(cid)
                continue
            selected.append(cid)
            if level < depth:
                fm = cfm(cid)
                parent_regime = fm.get("regime")
                for rid, lkind, lsrc in extract_typed_links(fm):
                    if rid in seen:
                        continue
                    rp = cpath(rid)
                    if rp is None:  # tolerate broken links
                        continue
                    rfm = readable_header(rp)
                    if rfm is None:  # nothing says which regime it is for or whether it has ended
                        continue
                    if parent_regime and rfm.get("regime") and parent_regime != rfm.get("regime"):
                        continue  # cross-regime auto-expansion guard (do NOT mark seen)
                    rcl = client_of_id(rid)
                    if rcl is not None and rcl != client:
                        continue  # cross-client / out-of-scope memory guard (do NOT mark seen)
                    if lifecycle.has_ended(rfm, day):
                        continue
                    overlap = 0
                    if q_toks:
                        rtext = f"{rid} {rfm.get('title', '')} {rfm.get('description', '')} {lsrc}"
                        overlap = len(q_toks & _rich_tokens(rtext))
                    found.append((overlap, rid, cid, lkind))
        for _, rid, from_cid, lkind in sorted(found, key=lambda item: -item[0]):
            if rid in seen:
                continue
            seen.add(rid)
            edge_info[rid] = (from_cid, lkind)
            if link_reasons is not None:
                link_reasons[rid] = {"from_id": from_cid, "kind": lkind}
            next_frontier.append(rid)
        frontier = next_frontier
        level += 1
    if max_chars is not None:
        kept: list[str] = []
        used = 0
        for cid in selected:
            text = cpath(cid).read_text()
            cost = _budget_chars(text)
            if kept and used + cost > max_chars:
                dropped.append(cid)
            else:
                kept.append(cid)
                used += cost
        selected = kept
    ended = {cid: fm for cid in selected if lifecycle.has_ended(fm := cfm(cid), day)}
    if index is None:
        index = load_index(concepts_dir, clients_dir) if corrections is None or ended else []
    if corrections is None:
        corrections = corrections_by_target(index)
    notices = {cid: lifecycle.ended_notice(fm, index, cid, day) for cid, fm in ended.items()}
    correction_ids: list[str] = []
    for cid in selected:
        for corr in corrections.get(cid, []):
            if corr in selected or corr in correction_ids:
                continue
            if cpath(corr) is not None:
                correction_ids.append(corr)
                if link_reasons is not None:
                    link_reasons[corr] = {"from_id": cid, "kind": "corrects"}
    all_ids = selected + correction_ids
    card_texts = {cid: cpath(cid).read_text() for cid in all_ids}

    def _format_bundle_card(cid: str) -> str:
        if cid in notices:
            return f"{card_texts[cid].rstrip()}\n\n{notices[cid]}\n"
        edge = edge_info.get(cid)
        if edge is not None and edge[1] in LINK_KIND_SET:
            from_id, lkind = edge
            return f"<!-- linked from {from_id} via {lkind} -->\n{card_texts[cid]}"
        return card_texts[cid]

    bundle = "\n\n---\n\n".join(_format_bundle_card(cid) for cid in all_ids)
    return {"card_ids": all_ids, "bundle": bundle, "card_texts": card_texts,
            "dropped": dropped, "corrections": correction_ids}
