"""Closed typed-link vocabulary and frontmatter link helpers shared across engine packages.

Card frontmatter may declare typed ``links:`` entries alongside or instead of legacy
untyped ``related:`` lists. Each typed link entry is a mapping with ``to`` (target card id),
``kind`` (one of the seven closed kinds in ``LINK_KINDS``), and an optional ``source``
verbatim citation or quote.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

# The closed 7-kind typed-link vocabulary shared across hive-gen, hive-serve, and
# hive-ingest (and mirrored by hive-prep with a parity test).
LINK_KINDS: tuple[str, ...] = (
    "stored_in",
    "exposed_by",
    "configured_by",
    "diagnosed_by",
    "contradicts",
    "part_of",
    "needs",
)
LINK_KIND_SET: frozenset[str] = frozenset(LINK_KINDS)


def extract_typed_links(fm: Mapping[str, Any]) -> list[tuple[str, str, str]]:
    """Return deduplicated ``(target_id, link_kind, source_cite)`` triples from frontmatter.

    Typed ``links:`` entries are collected first (entries with an unknown or missing kind
    fall back to ``"related"`` so serving tolerates mid-edit cards). Any legacy ``related:``
    target not already covered by a typed link is appended with kind ``"related"`` and an
    empty source citation.
    """
    triples: list[tuple[str, str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()
    typed_targets: set[str] = set()

    raw_links = fm.get("links")
    if isinstance(raw_links, list):
        for entry in raw_links:
            if not isinstance(entry, Mapping):
                continue
            to = entry.get("to")
            if not isinstance(to, str) or not to.strip():
                continue
            to = to.strip()
            raw_kind = entry.get("kind")
            kind = raw_kind if isinstance(raw_kind, str) and raw_kind in LINK_KIND_SET else "related"
            raw_source = entry.get("source")
            source = raw_source if isinstance(raw_source, str) else ""
            pair = (to, kind)
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)
            typed_targets.add(to)
            triples.append((to, kind, source))

    raw_related = fm.get("related")
    if isinstance(raw_related, list):
        for rid in raw_related:
            if not isinstance(rid, str) or not rid.strip():
                continue
            rid = rid.strip()
            if rid in typed_targets or (rid, "related") in seen_pairs:
                continue
            seen_pairs.add((rid, "related"))
            triples.append((rid, "related", ""))

    return triples


def extract_link_targets(fm: Mapping[str, Any]) -> list[str]:
    """Return unique target card ids from ``links:`` and ``related:``, preserving order."""
    targets: list[str] = []
    seen: set[str] = set()
    for to, _kind, _source in extract_typed_links(fm):
        if to not in seen:
            seen.add(to)
            targets.append(to)
    return targets


def validate_link_entries(
    raw_links: object,
    *,
    label: str = "card",
) -> tuple[list[tuple[str, str, str]], list[str]]:
    """Validate a frontmatter ``links:`` value against the closed 7-kind vocabulary.

    Returns ``(valid_triples, errors)``. ``None`` is accepted as absent (no links, no errors).
    """
    if raw_links is None:
        return [], []
    if not isinstance(raw_links, list):
        return [], [f"{label}: 'links' must be a list of link objects"]

    valid: list[tuple[str, str, str]] = []
    errors: list[str] = []
    allowed = ", ".join(LINK_KINDS)

    for idx, entry in enumerate(raw_links):
        if not isinstance(entry, Mapping):
            errors.append(f"{label}: links[{idx}] must be a mapping with 'to' and 'kind'")
            continue
        to = entry.get("to")
        kind = entry.get("kind")
        source = entry.get("source")
        entry_ok = True
        if not isinstance(to, str) or not to.strip():
            errors.append(f"{label}: links[{idx}] must have a non-empty string 'to'")
            entry_ok = False
        if not isinstance(kind, str) or kind not in LINK_KIND_SET:
            errors.append(
                f"{label}: links[{idx}] has invalid kind {kind!r} (expected one of: {allowed})"
            )
            entry_ok = False
        if source is not None and not isinstance(source, str):
            errors.append(f"{label}: links[{idx}] 'source' must be a string when present")
            entry_ok = False
        if entry_ok:
            assert isinstance(to, str) and isinstance(kind, str)
            valid.append((to.strip(), kind, source if isinstance(source, str) else ""))

    return valid, errors
