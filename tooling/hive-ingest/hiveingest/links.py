"""Deterministic cross-tier typed-link generation and verbatim source-quote verification.

This module builds typed ``links:`` frontmatter entries in pure code (no LLM calls):

- ``stored_in``: concept cards to matching compact schema cards under ``/db/schemas/``;
- ``exposed_by``: concept cards referencing a parent ``/db/howto/<area>/<slug>`` page to its
  child operation sub-pages (``/db/howto/<area>/<slug>--<step>``);
- ``diagnosed_by`` / ``configured_by``: deterministic reverse links where a sibling
  troubleshooting or configuration concept card already links to a concept card.

Where code cannot match names deterministically, ``verify_proposed_link`` checks a proposed
typed link against a verbatim quote from the source text, with an optional calibrated Jev
semantic check through the existing ``hivegen.systemone`` / ``hiveingest.ladder`` contract.
"""
from __future__ import annotations

import re
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from hivegen.links import LINK_KIND_SET, LINK_KINDS, extract_link_targets
from hivegen.records import RECORD, TEXT
from hivegen.systemone import (
    SystemOne,
    SystemOneTransient,
    noul_question,
    parse_noul,
    parse_response,
)

from hiveingest.ladder import EDGE, MODEL, calibration_for

_FRONT_MATTER = re.compile(
    r"\A\ufeff?---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE | re.DOTALL
)
_CARD_LINK_RE = re.compile(r"\(/card/([^)\s#]+)\)")
_CAMEL_TRANSITION_RE = re.compile(r"[a-z][A-Z]|[A-Z]{2,}[a-z]")
_SLUG_TOKEN_RE = re.compile(r"[a-z0-9]+")

_TROUBLESHOOTING_TOKENS = frozenset({"troubleshooting", "troubleshoot", "diagnostics", "diagnostic"})
_CONFIGURATION_TOKENS = frozenset({"configuration", "config", "settings", "setup"})
_BUILT_KINDS = ("stored_in", "exposed_by", "configured_by", "diagnosed_by")


class LinkBuildError(ValueError):
    """A corpus path or link-building request that is refused. Nothing changed."""


@dataclass(frozen=True)
class _CardDoc:
    id: str
    path: Path
    front: dict[str, Any]
    body: str
    raw: str

    @property
    def product(self) -> str | None:
        val = self.front.get("product")
        return val.strip() if isinstance(val, str) and val.strip() else None

    @property
    def top_folder(self) -> str:
        return self.id.split("/", 1)[0]

    @property
    def regime(self) -> str | None:
        val = self.front.get("regime")
        return val.strip() if isinstance(val, str) and val.strip() else None

    @property
    def card_type(self) -> str:
        val = self.front.get("type")
        return val.strip() if isinstance(val, str) and val.strip() else "concept"

    @property
    def text(self) -> str:
        title = str(self.front.get("title") or "")
        desc = str(self.front.get("description") or "")
        return f"{title}\n{desc}\n{self.body}"


@dataclass(frozen=True)
class LinkVerification:
    """Result of verifying a proposed typed link against a verbatim source quote."""

    to: str
    kind: str
    source: str
    verified: bool
    actor: str
    quote_matched: bool
    match_mode: str
    jev_verdict: str | None = None
    jev_probability: float | None = None
    reason: str = ""


def _resolve_concepts_dir(corpus: str | Path) -> Path:
    given = str(corpus).strip()
    if not given:
        raise LinkBuildError("corpus path is empty: provide a corpus or concepts directory")
    root = Path(given).expanduser()
    if not root.is_dir():
        raise LinkBuildError(f"corpus path {given!r} is not an existing directory")
    concepts = root / "concepts"
    return concepts.resolve() if concepts.is_dir() else root.resolve()


def _db_subtier(card_id: str) -> tuple[str, str, str] | None:
    """Return ``(prefix, subtier, rest)`` for cards under ``.../db/<subtier>/...``, else None."""
    parts = card_id.split("/")
    if "db" not in parts[:-1]:
        return None
    idx = parts.index("db")
    prefix = "/".join(parts[:idx])
    subtier = parts[idx + 1]
    rest = "/".join(parts[idx + 2 :])
    return prefix, subtier, rest


def _scan_cards(concepts_dir: Path) -> dict[str, _CardDoc]:
    cards: dict[str, _CardDoc] = {}
    for path in sorted(concepts_dir.rglob("*.md")):
        if path.name in ("index.md", "log.md"):
            continue
        if path.name == TEXT and (path.parent / RECORD).is_file():
            continue
        if not path.resolve().is_relative_to(concepts_dir):
            continue
        try:
            raw = path.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise LinkBuildError(f"cannot read card {path}: {exc}") from exc
        match = _FRONT_MATTER.match(raw)
        if match is None:
            continue
        try:
            fm = yaml.safe_load(match[1])
        except yaml.YAMLError as exc:
            raise LinkBuildError(f"invalid YAML frontmatter in {path}: {exc}") from exc
        if not isinstance(fm, dict):
            continue
        cid = path.relative_to(concepts_dir).with_suffix("").as_posix()
        cards[cid] = _CardDoc(cid, path, fm, raw[match.end() :], raw)
    if not cards:
        raise LinkBuildError(f"no cards found under {concepts_dir}")
    return cards


def _is_concept_card(card: _CardDoc) -> bool:
    if _db_subtier(card.id) is not None:
        return False
    if card.card_type != "concept":
        return False
    return "corrections" not in card.id.split("/")[:-1]


def _schema_name(card_id: str) -> str:
    leaf = card_id.rsplit("/", 1)[-1]
    return leaf.split("~", 1)[0]


def _schema_group(card_id: str) -> str:
    info = _db_subtier(card_id)
    if info is None:
        return ""
    _, _, rest = info
    parts = rest.split("/")
    return parts[0] if len(parts) >= 2 else ""


def _without_built_links(front: dict[str, Any]) -> dict[str, Any]:
    """Frontmatter minus ``links:`` of the kinds this builder writes, so output is never input."""
    links = front.get("links")
    if not isinstance(links, list):
        return front
    kept = [e for e in links if not (isinstance(e, dict) and e.get("kind") in _BUILT_KINDS)]
    return {**front, "links": kept}


def _referenced_ids(front: dict[str, Any], body: str) -> list[str]:
    refs: list[str] = []
    seen: set[str] = set()
    for target in extract_link_targets(front):
        if target not in seen:
            seen.add(target)
            refs.append(target)
    for match in _CARD_LINK_RE.findall(body):
        target = match.strip().strip("/")
        if target and target not in seen:
            seen.add(target)
            refs.append(target)
    return refs


def _same_product_or_folder(a: _CardDoc, b: _CardDoc) -> bool:
    if a.product and b.product:
        return a.product == b.product
    return a.top_folder == b.top_folder


def _is_specific_identifier(name: str) -> bool:
    if len(name) < 3:
        return False
    if "_" in name or "-" in name:
        return True
    if _CAMEL_TRANSITION_RE.search(name):
        return True
    return len(name) >= 4 and name.isupper() and name.isalpha()


def _mentions_schema(text: str, schema_name: str, *, allow_plain_word: bool) -> bool:
    if len(schema_name) < 3:
        return False
    escaped = re.escape(schema_name)
    if _is_specific_identifier(schema_name):
        return re.search(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", text) is not None
    if f"`{schema_name}`" in text:
        return True
    if allow_plain_word:
        return re.search(rf"(?<![A-Za-z0-9_]){escaped}(?![A-Za-z0-9_])", text) is not None
    return False


def _reverse_link_kinds(card: _CardDoc) -> list[str]:
    """Return reverse link kind(s) a concept card confers onto targets it links to."""
    doc_type = str(card.front.get("doc_type") or "").strip().lower()
    concept_kind = str(card.front.get("concept_kind") or "").strip().lower()
    if doc_type == "troubleshooting" or concept_kind == "troubleshooting":
        return ["diagnosed_by"]
    if doc_type == "config-guide" or concept_kind in {"configuration", "config"}:
        return ["configured_by"]

    tags = {t.strip().lower() for t in (card.front.get("tags") or []) if isinstance(t, str)}
    slug_tokens = set(_SLUG_TOKEN_RE.findall(card.id.rsplit("/", 1)[-1].lower()))
    kinds: list[str] = []
    if "troubleshooting" in tags or (slug_tokens & _TROUBLESHOOTING_TOKENS):
        kinds.append("diagnosed_by")
    if (tags & {"configuration", "config-guide"}) or (slug_tokens & _CONFIGURATION_TOKENS):
        kinds.append("configured_by")
    return kinds


def _with_links(card: _CardDoc, merged: list[Any], added: list[dict[str, str]]) -> str:
    """The card's text with ``added`` links written and every byte outside ``links:`` kept."""
    match = _FRONT_MATTER.match(card.raw)
    assert match is not None
    front = match[1]
    pairs = yaml.compose(front, Loader=yaml.SafeLoader).value
    start = end = len(front)
    entries, header, indent = added, "links:\n", 0
    for index, (key, value) in enumerate(pairs):
        if key.value != "links":
            continue
        end = len(front)
        if index + 1 < len(pairs):
            end = front.rfind("\n", 0, pairs[index + 1][0].start_mark.index) + 1
        lines = front[:end].splitlines(keepends=True)
        while lines and (not lines[-1].strip() or lines[-1].startswith("#")):
            lines.pop()
        end = len("".join(lines))
        if isinstance(value, yaml.SequenceNode) and not value.flow_style:
            start, entries, header, indent = end, added, "", value.start_mark.column
        else:
            start = front.rfind("\n", 0, key.start_mark.index) + 1
            entries, header, indent = merged, "links:\n", 0
    dumped = yaml.safe_dump(entries, sort_keys=False, allow_unicode=True, width=100)
    block = header + textwrap.indent(dumped, " " * indent)
    if "\r\n" in front:
        block = block.replace("\n", "\r\n")
    updated = front[:start] + block + front[end:]
    try:
        written = yaml.safe_load(updated)
    except yaml.YAMLError:
        written = None
    if written != {**card.front, "links": merged}:
        raise LinkBuildError(
            f"cannot add links to {card.path} without rewriting the rest of its frontmatter"
        )
    return card.raw[: match.start(1)] + updated + card.raw[match.end(1) :]


def build_links(
    corpus: str | Path,
    *,
    dry_run: bool = False,
    product: str | None = None,
) -> dict[str, Any]:
    """Deterministically generate and merge cross-tier typed links across a corpus.

    Preserves existing manual/verified ``links:`` entries and legacy ``related:`` lists,
    deduplicating by ``(to, kind)``. Writes nothing unless every changed card can be written.
    Never calls a model.
    """
    concepts_dir = _resolve_concepts_dir(corpus)
    cards = _scan_cards(concepts_dir)

    concept_cards: dict[str, _CardDoc] = {}
    schema_cards: dict[str, _CardDoc] = {}
    module_cards: dict[str, _CardDoc] = {}
    howto_children: dict[str, list[str]] = {}

    for cid, card in cards.items():
        tier = _db_subtier(cid)
        if tier is None:
            if _is_concept_card(card):
                concept_cards[cid] = card
            continue
        _prefix, subtier, _rest = tier
        if subtier == "schemas" and "~part-" not in cid.rsplit("/", 1)[-1]:
            schema_cards[cid] = card
        elif subtier == "modules":
            module_cards[cid] = card
        elif subtier == "howto":
            parent_dir, leaf = cid.rsplit("/", 1)
            if "--" in leaf:
                parent_id = f"{parent_dir}/{leaf.split('--', 1)[0]}"
                howto_children.setdefault(parent_id, []).append(cid)

    for children in howto_children.values():
        children.sort()

    # Index compact schema cards by canonical name for fast deterministic lookup.
    schemas_by_name: dict[str, list[_CardDoc]] = {}
    for scard in schema_cards.values():
        schemas_by_name.setdefault(_schema_name(scard.id), []).append(scard)
    for group in schemas_by_name.values():
        group.sort(key=lambda c: c.id)

    proposals: dict[str, list[tuple[str, str]]] = {cid: [] for cid in concept_cards}

    def propose(source_id: str, target_id: str, kind: str) -> None:
        if source_id == target_id or kind not in LINK_KIND_SET:
            return
        if source_id not in proposals:
            return
        proposals[source_id].append((target_id, kind))

    # Pass 1: outgoing `stored_in` (schemas) and `exposed_by` (child how-to sub-pages).
    for cid, card in sorted(concept_cards.items()):
        if product is not None and card.product != product and card.top_folder != product:
            continue
        refs = _referenced_ids(card.front, card.body)
        evidence = set(_referenced_ids(_without_built_links(card.front), card.body))
        referenced_prefixes: set[str] = set()
        referenced_groups: set[tuple[str, str]] = set()
        module_schemas: set[str] = set()

        for ref in refs:
            if ref in schema_cards:
                propose(cid, ref, "stored_in")
            if ref in howto_children:
                for child_id in howto_children[ref]:
                    propose(cid, child_id, "exposed_by")
            ref_tier = _db_subtier(ref)
            if ref_tier is not None and ref in evidence:
                ref_prefix, ref_subtier, ref_rest = ref_tier
                referenced_prefixes.add(ref_prefix)
                if ref_subtier in ("modules", "howto", "schemas"):
                    grp = ref_rest.split("/", 1)[0] if "/" in ref_rest else ""
                    if grp:
                        referenced_groups.add((ref_prefix, grp))
            if ref in module_cards:
                for target in extract_link_targets(module_cards[ref].front):
                    if target in schema_cards:
                        module_schemas.add(target)

        # Match schema cards referenced by name in the concept card's text.
        text = card.text
        for sname, candidates in sorted(schemas_by_name.items()):
            in_scope: list[_CardDoc] = []
            for scard in candidates:
                stier = _db_subtier(scard.id)
                sprefix = stier[0] if stier else ""
                if _same_product_or_folder(card, scard) or sprefix in referenced_prefixes:
                    in_scope.append(scard)
            if not in_scope:
                continue
            in_mod = [s for s in in_scope if s.id in module_schemas]
            in_grp = [
                s
                for s in in_scope
                if ((_db_subtier(s.id) or ("", "", ""))[0], _schema_group(s.id)) in referenced_groups
            ]
            allow_plain = bool(in_mod or in_grp)
            if not _mentions_schema(text, sname, allow_plain_word=allow_plain):
                continue
            chosen = in_mod or in_grp or (in_scope if len(in_scope) == 1 else [])
            for scard in chosen:
                propose(cid, scard.id, "stored_in")

    # Pass 2: deterministic reverse links (`diagnosed_by`, `configured_by`).
    for cid, card in sorted(concept_cards.items()):
        rev_kinds = _reverse_link_kinds(card)
        if not rev_kinds:
            continue
        for target_id in extract_link_targets(_without_built_links(card.front)):
            target = concept_cards.get(target_id)
            if target is None or target.id == cid:
                continue
            if product is not None and target.product != product and target.top_folder != product:
                continue
            if not _same_product_or_folder(card, target):
                continue
            if card.regime and target.regime and card.regime != target.regime:
                continue
            for rev_kind in rev_kinds:
                propose(target.id, cid, rev_kind)

    # Merge with existing links, preserve manual entries, deduplicate by (to, kind).
    by_kind: dict[str, int] = {}
    changes: list[dict[str, Any]] = []
    links_added = 0
    writes: list[tuple[Path, str]] = []

    for cid in sorted(proposals):
        card = concept_cards[cid]
        if product is not None and card.product != product and card.top_folder != product:
            continue
        proposed = proposals[cid]
        if not proposed:
            continue
        raw_existing = card.front.get("links")
        if raw_existing is not None and not isinstance(raw_existing, list):
            raise LinkBuildError(f"'links' in {card.path} is not a list")
        merged: list[Any] = list(raw_existing or [])
        seen_pairs: set[tuple[str, str]] = {
            (str(e["to"]).strip(), str(e["kind"]).strip())
            for e in merged
            if isinstance(e, dict)
            and isinstance(e.get("to"), str)
            and isinstance(e.get("kind"), str)
        }
        added: list[dict[str, str]] = []
        for target_id, kind in sorted(set(proposed), key=lambda item: (item[1], item[0])):
            if (target_id, kind) in seen_pairs:
                continue
            seen_pairs.add((target_id, kind))
            entry = {"to": target_id, "kind": kind}
            merged.append(entry)
            added.append(entry)
            by_kind[kind] = by_kind.get(kind, 0) + 1
            links_added += 1

        if added:
            changes.append({"card_id": cid, "added": added})
            writes.append((card.path, _with_links(card, merged, added)))

    if not dry_run:
        for path, text in writes:
            path.write_bytes(text.encode("utf-8"))

    scanned_count = sum(
        1
        for c in concept_cards.values()
        if product is None or c.product == product or c.top_folder == product
    )
    return {
        "corpus": str(concepts_dir),
        "dry_run": dry_run,
        "cards_scanned": scanned_count,
        "cards_updated": len(changes),
        "links_added": links_added,
        "by_kind": by_kind,
        "changes": changes,
    }


def _normalize_ws(text: str) -> str:
    return " ".join(text.split())


def verify_proposed_link(
    from_card_id: str,
    to_card_id: str,
    kind: str,
    quote: str,
    source_text: str,
    *,
    target_title: str = "",
    target_description: str = "",
    client: SystemOne | None = None,
    model: str = MODEL,
) -> LinkVerification:
    """Verify a proposed typed link against a verbatim quote in ``source_text``.

    Always validates the closed 7-kind link vocabulary and checks that ``quote`` appears
    verbatim (exact or whitespace-normalized) in ``source_text``. When a ``SystemOne``
    ``client`` is provided, additionally asks the calibrated Jev model whether the quote
    directly supports the proposed typed link, failing closed below the calibrated floor.
    """
    to_clean = to_card_id.strip() if isinstance(to_card_id, str) else ""
    quote_clean = quote.strip() if isinstance(quote, str) else ""

    if not to_clean:
        return LinkVerification(
            to=to_clean,
            kind=kind,
            source=quote_clean,
            verified=False,
            actor="code",
            quote_matched=False,
            match_mode="none",
            reason="target card id must be a non-empty string",
        )
    if not isinstance(kind, str) or kind not in LINK_KIND_SET:
        allowed = ", ".join(LINK_KINDS)
        return LinkVerification(
            to=to_clean,
            kind=str(kind),
            source=quote_clean,
            verified=False,
            actor="code",
            quote_matched=False,
            match_mode="none",
            reason=f"invalid link kind {kind!r} (expected one of: {allowed})",
        )
    if not quote_clean:
        return LinkVerification(
            to=to_clean,
            kind=kind,
            source=quote_clean,
            verified=False,
            actor="code",
            quote_matched=False,
            match_mode="none",
            reason="source quote must be non-empty",
        )

    if quote_clean in source_text:
        match_mode = "exact"
    elif _normalize_ws(quote_clean) in _normalize_ws(source_text):
        match_mode = "normalized_whitespace"
    else:
        return LinkVerification(
            to=to_clean,
            kind=kind,
            source=quote_clean,
            verified=False,
            actor="code",
            quote_matched=False,
            match_mode="none",
            reason="quote not found verbatim in source text",
        )

    if client is None:
        return LinkVerification(
            to=to_clean,
            kind=kind,
            source=quote_clean,
            verified=True,
            actor="code",
            quote_matched=True,
            match_mode=match_mode,
            reason=f"verbatim quote matched ({match_mode})",
        )

    floors = calibration_for(model, EDGE)
    state = {
        "from_card": from_card_id,
        "to_card": to_clean,
        "target_title": target_title,
        "target_description": target_description,
        "link_kind": kind,
        "quote": quote_clean,
    }
    question_id = "link_supported"
    questions = {
        question_id: noul_question(
            (
                f"Does the verbatim `quote` directly support a `{kind}` link from "
                f"`{from_card_id}` to `{to_clean}`?"
            ),
            "The quote directly establishes this typed relationship to the target card.",
            "The quote does not establish this typed relationship or refers to something else.",
        )
    }
    try:
        raw = client.ask(state, questions, model=model)
    except SystemOneTransient as exc:
        return LinkVerification(
            to=to_clean,
            kind=kind,
            source=quote_clean,
            verified=False,
            actor="jev",
            quote_matched=True,
            match_mode=match_mode,
            jev_verdict="failed",
            reason=f"Jev transient error: {str(exc)[:200]}",
        )

    response = parse_response(raw, questions)
    prob = parse_noul(response.answers[question_id]) if response is not None else None
    if prob is None:
        return LinkVerification(
            to=to_clean,
            kind=kind,
            source=quote_clean,
            verified=False,
            actor="jev",
            quote_matched=True,
            match_mode=match_mode,
            jev_verdict="failed",
            reason="Jev returned an unusable answer",
        )

    if prob >= floors.act:
        return LinkVerification(
            to=to_clean,
            kind=kind,
            source=quote_clean,
            verified=True,
            actor="jev",
            quote_matched=True,
            match_mode=match_mode,
            jev_verdict="supported",
            jev_probability=prob,
            reason=f"Jev confirmed link (probability {prob:.2f} >= {floors.act:.2f})",
        )
    if 1.0 - prob >= floors.act:
        return LinkVerification(
            to=to_clean,
            kind=kind,
            source=quote_clean,
            verified=False,
            actor="jev",
            quote_matched=True,
            match_mode=match_mode,
            jev_verdict="unsupported",
            jev_probability=prob,
            reason=f"Jev rejected link (probability {prob:.2f})",
        )
    return LinkVerification(
        to=to_clean,
        kind=kind,
        source=quote_clean,
        verified=False,
        actor="jev",
        quote_matched=True,
        match_mode=match_mode,
        jev_verdict="uncertain",
        jev_probability=prob,
        reason=f"Jev below act floor (probability {prob:.2f} < {floors.act:.2f})",
    )
