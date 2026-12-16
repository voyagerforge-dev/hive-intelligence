"""Read-only verification of corpus cards against their cited raw source records.

Runs two complementary checks without modifying any corpus file, persisting embeddings, or sending
card text to an external LLM (keeping private `clients/<client>/...` cards offline-safe):

1. Deterministic Exact-ID Existence Gate (always runs, zero ML dependencies):
   Extracts concrete technical identifiers from each card body and checks that every identifier
   exists verbatim (case-exact, with token boundaries and clean backtick/punctuation
   normalization) in at least one cited source record. Matching is relaxed only for identifiers
   wrapped inside a PDF table cell, dotted-prefix tokens, and `/api/` paths with one leading
   component. Missing identifiers emit a blocking `exact_id_missing` finding. The finding is a
   `warn` tagged `partial_sources` when the card also cites non-record sources or a record that
   does not resolve.

2. Optional Local NLI Contradiction and Dropped-Caveat Audit (via `ReaderNliVerifier` or
   `DebertaXsmallOnnxVerifier`):
   - Direction A (Card Claim -> Cited Source): blocks on high-confidence 3-class NLI contradictions
     (`contradiction >= 0.80`) on pure record cards (downgrading to `warn` tagged `partial_sources`
     when the card also cites non-record sources), warns
     on binary-backend non-entailments (`entailment < 0.50`, never blocking or mislabeling binary
     `not_entailment` as a contradiction), and runs a targeted `enum_default_check` guardrail for
     swapped enum defaults when sibling `UPPER_SNAKE` options share a source premise.
   - Direction B (Cited Source Caveat -> Card Coverage): mines conditional, warning, limit,
     exclusion, requirement, and default sentences from cited sources and warns (`dropped_caveat`,
     never blocking) when the card passage does not entail them.
"""
from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from hivegen.exact_index import (
    _EXACT_PATTERNS,
    _MARKDOWN_ANCHOR,
    _MD_ROW_ID,
    _URL_ORIGIN,
    _accept_tracked,
    _validate_match,
    extract_exact_identifiers,
)
from hivegen.records import (
    _ID,
    DIAGRAM,
    DOC,
    KINDS,
    RECORD,
    Element,
    Library,
    RecordError,
    RecordId,
    Unresolved,
    Version,
    _normalize_spaced_identifiers,
    parse_id,
    record_roots,
    require_shared_records,
)

from hiveingest.local_ml import NliVerifier, ResolvedVerifier
from hiveingest.reader import NliScore

CONTRADICTION_BLOCK_THRESHOLD = 0.80
ENTAILMENT_THREE_CLASS_THRESHOLD = 0.75
ENTAILMENT_BINARY_THRESHOLD = 0.50
DROPPED_CAVEAT_THRESHOLD = 0.75
NLI_BATCH_SIZE = 64
TOP_PREMISES_PER_CLAIM = 2
MAX_CAVEATS_PER_CARD = 50
MAX_PREMISE_CHARS = 900
MAX_EXCERPT_CHARS = 240

_CONCEPTS = "concepts"
_CLIENTS = "clients"
_SOURCES = "sources"
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)

_FRONT_MATTER = re.compile(
    r"\A\ufeff?---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE | re.DOTALL
)
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(?:```|~~~)")
_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_MD_LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
_MD_FENCE_CHARS_RE = re.compile(r"(?:\*\*|__|~~|`)+")
_MD_STAR_EMPH_RE = re.compile(r"(?<!\w)\*([^\n*]+)\*(?!\w)")
_MD_UNDER_EMPH_RE = re.compile(r"(?<!\w)_([^\n_]+)_(?!\w)")
_RECORD_LIKE_REF_RE = re.compile(
    r"(?:[^/@#\s]+/)*(?:doc|mapping|table|diagram)/[^/@#\s]+(?:@\S*)?(?:#\S*)?"
)
_UNVERSIONED_RECORD_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])(?:[^/@#\s]+/)*(?:doc|mapping|table|diagram)/[^/@#\s]+"
    r"(?:#\S*)?"
)
_SNAKE_2_RE = re.compile(r"(?<![A-Za-z0-9_])[a-z][a-z0-9]*_[a-z0-9]+(?![A-Za-z0-9_])")
_UPPER_SNAKE_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+(?![A-Za-z0-9_])")
_WORD_RE = re.compile(r"[a-z0-9]{2,}")
_FIGURE_OCR_PREFIXES = ("[[figure ", "Diagram:", "Text in the picture:")
_TEMPLATE_PLACEHOLDER_RE = re.compile(
    r"\{\{[^{}\n]+\}\}"
    r"|(?<![A-Za-z0-9_])<[A-Za-z][A-Za-z0-9_.:/-]*(?:[ \t][A-Za-z0-9_.:/-]+){0,3}>"
    r"|%[A-Za-z][A-Za-z0-9_.-]*%"
)
_HORIZONTAL_WS_RE = re.compile(r"[ \t]+")
_RAW_ROW_DUMP_RE = re.compile(r"^row\s*:", re.IGNORECASE)
_ALPHA_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9'-]*")
_TITLE_MINOR_WORDS = frozenset({
    "a", "an", "and", "as", "at", "by", "for", "from", "in", "into",
    "of", "on", "or", "per", "the", "to", "via", "vs", "with",
})
_CLAUSE_VERB_RE = re.compile(
    r"\b(?:"
    r"is|are|was|were|be|been|being|has|have|had|do|does|did|"
    r"can|cannot|could|will|would|shall|should|may|might|must|"
    r"never|unless|if|when|while|until|"
    r"requires|allows|enables|disables|prevents|blocks|causes|triggers|"
    r"returns|fails|expires|applies|occurs|exceeds|supports|rejects|accepts|"
    r"includes|excludes|overrides|replaces|ignores|skips|drops|uses|sets|needs"
    r")\b",
    re.IGNORECASE,
)

_ADMONITION_CUE_RE = re.compile(
    r"\b(?:not|never|cannot|caution|deprecated|prohibited|must|only|unless|except)\b"
    r"|\bwarning\s*:",
    re.IGNORECASE,
)

_SKIP_SECTION_TITLES = frozenset({
    "related",
    "related cards",
    "citations",
    "sources",
    "references",
    "links",
    "see also",
})

_ENUM_MODIFIER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("default", re.compile(r"\b(?:by\s+default|defaults?|defaulted)\b", re.IGNORECASE)),
    ("only", re.compile(r"\bonly\b", re.IGNORECASE)),
    ("always", re.compile(r"\balways\b", re.IGNORECASE)),
)
_NEGATED_MODIFIER_RE = re.compile(
    r"\b(?:not|never|no\s+longer|instead\s+of|rather\s+than|non-)\s*(?:the\s+)?(?:default|only|always)\b"
    r"|\bdefault\s*[:=]\s*(?:no|false|none|off)\b",
    re.IGNORECASE,
)
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[.!?;])\s+|\n+")
_SUBCLAUSE_SPLIT_RE = re.compile(
    r",\s*(?:whereas|while|unlike|but|however|although|though)\b", re.IGNORECASE
)

_CAVEAT_CUE_RE = re.compile(
    r"\b(?:"
    r"must(?:\s+not)?|only\s+(?:if|when)|unless|except|requires?|required|"
    r"defaults?|defaulted|cannot|can\s+not|never|warning|caution|"
    r"not\s+recommended|not\s+supported|do\s+not|does\s+not|"
    r"limits?|maximum|minimum|timeout|deprecated|prohibited"
    r")\b|\b(?:note|important)\s*:",
    re.IGNORECASE,
)

_ABBREVIATIONS = frozenset({"e.g.", "i.e.", "etc.", "vs.", "mr.", "ms.", "dr.", "no.", "fig."})

_BM25_STOPWORDS = frozenset({
    "about", "after", "all", "also", "and", "any", "are", "been", "before", "being", "between",
    "both", "but", "can", "could", "did", "does", "done", "each", "for", "from", "had", "has",
    "have", "here", "how", "into", "its", "just", "may", "might", "more", "most", "not", "one",
    "only", "onto", "other", "our", "out", "over", "per", "see", "shall", "should", "some",
    "such", "than", "that", "the", "their", "them", "then", "there", "these", "they", "this",
    "through", "two", "under", "upon", "use", "used", "using", "very", "via", "was", "well",
    "were", "what", "when", "where", "which", "while", "who", "why", "will", "with", "would",
    "you", "your",
})

_FINDING_KINDS = (
    "exact_id_missing",
    "nli_contradiction",
    "nli_not_entailed",
    "enum_default_check",
    "dropped_caveat",
    "unresolved_citation",
)


class VerifyError(ValueError):
    """Refusal raised for invalid corpus, records, or card-filter arguments."""


@dataclass(frozen=True)
class VerificationTarget:
    """One card (on disk or proposed in memory) to verify against cited source records."""

    card_id: str
    body: str
    front: Mapping[str, Any]
    libraries: Sequence[Library]
    extra_refs: Sequence[str] = ()
    decision_id: str | None = None


@dataclass(frozen=True)
class _CardEntry:
    id: str
    path: Path
    client: str | None
    front: dict[str, Any]
    body: str


@dataclass(frozen=True)
class _SourcePremise:
    record_cite: str
    text: str
    parent_text: str


@dataclass(frozen=True)
class _SourceCorpus:
    cited_cites: tuple[str, ...]
    exact_tokens_cased: frozenset[str]
    normalized_text: str
    cell_text: str
    collapsed_text: str
    premises: tuple[_SourcePremise, ...]
    caveats: tuple[tuple[str, str], ...]  # (record_cite, caveat_sentence)


@dataclass(frozen=True)
class _PendingClaimPair:
    target_index: int
    card_id: str
    cited_records: tuple[str, ...]
    claim_index: int
    claim_text: str
    premise: _SourcePremise
    partial_sources: bool = False
    unverified_sources: int = 0
    hybrid_card: bool = False
    decision_id: str | None = None


@dataclass(frozen=True)
class _PendingCaveatPair:
    target_index: int
    card_id: str
    cited_records: tuple[str, ...]
    source_record: str
    caveat_text: str
    card_passage: str
    decision_id: str | None = None


# -- Path validation & card discovery ------------------------------------------------------------


def _require_existing_dir(value: str | Path, setting: str) -> Path:
    given = str(value).strip()
    if not given:
        raise VerifyError(f"{setting} must name an existing directory (got empty value)")
    path = Path(given).expanduser()
    if not path.is_dir():
        raise VerifyError(f"{setting} must name an existing directory, got {given!r}")
    return path.resolve()


def split_frontmatter(raw: str) -> tuple[dict[str, Any], str]:
    """Split optional YAML frontmatter from raw card text, falling back to an empty dict."""
    match = _FRONT_MATTER.match(raw)
    if not match:
        return {}, raw
    try:
        front = yaml.load(match[1], Loader=_LOADER)
    except yaml.YAMLError:
        return {}, raw
    if not isinstance(front, dict):
        return {}, raw
    return front, raw[match.end() :]


def _parse_card_file(path: Path, card_id: str, client: str | None) -> _CardEntry:
    try:
        raw = path.read_text(encoding="utf-8")
        match = _FRONT_MATTER.match(raw)
        front = yaml.load(match[1], Loader=_LOADER) if match else None
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise VerifyError(f"card {card_id!r} cannot be read: {type(error).__name__}") from error
    if not isinstance(front, dict):
        return _CardEntry(id=card_id, path=path, client=client, front={}, body=raw)
    body = raw[match.end() :] if match is not None else raw
    return _CardEntry(id=card_id, path=path, client=client, front=front, body=body)


def _iter_card_paths(root: Path) -> Iterator[tuple[Path, str, str | None]]:
    """Yield `(path, card_id, client)` for every card under `concepts/` and `clients/`."""
    concepts_dir = root / _CONCEPTS
    if concepts_dir.is_dir():
        concepts_resolved = concepts_dir.resolve()
        for path in sorted(concepts_dir.rglob("*.md")):
            relative = path.relative_to(concepts_dir)
            if (
                path.name in ("index.md", "log.md")
                or "db" in relative.parts[:-1]
                or (path.parent / RECORD).is_file()
                or not path.resolve().is_relative_to(concepts_resolved)
            ):
                continue
            card_id = relative.with_suffix("").as_posix()
            yield path, card_id, None

    clients_dir = root / _CLIENTS
    if clients_dir.is_dir():
        clients_resolved = clients_dir.resolve()
        for folder in sorted(clients_dir.iterdir()):
            if not folder.is_dir() or folder.name.startswith("."):
                continue
            client = folder.name
            folder_resolved = folder.resolve()
            if not folder_resolved.is_relative_to(clients_resolved):
                continue
            for path in sorted(folder.rglob("*.md")):
                relative = path.relative_to(folder)
                if (
                    path.name in ("index.md", "log.md")
                    or not relative.parts
                    or relative.parts[0] in KINDS.values()
                    or "db" in relative.parts[:-1]
                    or (path.parent / RECORD).is_file()
                    or not path.resolve().is_relative_to(folder_resolved)
                ):
                    continue
                card_id = f"{_CLIENTS}/{client}/{relative.with_suffix('').as_posix()}"
                yield path, card_id, client


def discover_card_ids(root: Path) -> frozenset[str]:
    """Return every card id under `concepts/` and `clients/` without reading card bodies."""
    return frozenset(card_id for _, card_id, _ in _iter_card_paths(root))


def _discover_cards(root: Path) -> list[_CardEntry]:
    """Read all cards under `concepts/` and `clients/` without modifying anything on disk."""
    cards = [_parse_card_file(path, card_id, client) for path, card_id, client in _iter_card_paths(root)]
    cards.sort(key=lambda item: item.id)
    return cards


def _normalize_card_selector(raw: str) -> str:
    cleaned = raw.strip().lstrip("/")
    cleaned = cleaned.removesuffix(".md")
    return cleaned.removeprefix(f"{_CONCEPTS}/")


def _filter_cards(
    all_cards: Sequence[_CardEntry],
    *,
    cards: Sequence[str] | None = None,
    prefix: str | None = None,
) -> list[_CardEntry]:
    by_id = {card.id: card for card in all_cards}
    selected = list(all_cards)

    if cards:
        requested: list[str] = []
        seen: set[str] = set()
        for raw_id in cards:
            norm = _normalize_card_selector(raw_id)
            if not norm:
                raise VerifyError("--card must name a non-empty card id")
            if norm not in by_id:
                raise VerifyError(f"card {raw_id!r} was not found in corpus")
            if norm not in seen:
                seen.add(norm)
                requested.append(norm)
        selected = [by_id[card_id] for card_id in requested]

    if prefix is not None:
        norm_prefix = prefix.strip().lstrip("/").removeprefix(f"{_CONCEPTS}/")
        if norm_prefix:
            selected = [card for card in selected if card.id.startswith(norm_prefix)]

    return selected


def cites_sources(front: Mapping[str, Any]) -> bool:
    """Whether a card front lists any source, record or not. `verify-cards` skips a card without."""
    refs, unverified, malformed = _card_source_refs(front)
    return bool(refs or unverified or malformed)


def _card_source_refs(
    front: Mapping[str, Any],
) -> tuple[list[tuple[str, RecordId]], int, list[str]]:
    """Return `(record_refs, unverified_source_count, malformed_record_refs)` from `sources:`.

    A malformed record ref is a `kind: record` entry or a record-shaped string that `parse_id`
    rejects, such as an unversioned `product/doc/name`. It is not a non-record source.
    """
    sources = front.get("sources")
    if sources is None:
        return [], 0, []
    items = sources if isinstance(sources, list) else [sources]
    parsed: list[tuple[str, RecordId]] = []
    malformed: list[str] = []
    unverified_count = 0
    for item in items:
        if item is None:
            continue
        declared_record = False
        if isinstance(item, Mapping):
            if not item:
                continue
            raw_ref = item.get("ref")
            declared_record = item.get("kind") == "record"
        elif isinstance(item, str):
            raw_ref = item
        else:
            unverified_count += 1
            continue
        cleaned = raw_ref.strip() if isinstance(raw_ref, str) else ""
        if not cleaned and not declared_record:
            if isinstance(item, Mapping):
                unverified_count += 1
            continue
        record_id = parse_id(cleaned) if cleaned else None
        if record_id is not None:
            parsed.append((cleaned, record_id))
        elif declared_record or _RECORD_LIKE_REF_RE.fullmatch(cleaned):
            malformed.append(cleaned or str(raw_ref))
        else:
            unverified_count += 1
    return parsed, unverified_count, malformed


# -- Text & identifier extraction helpers --------------------------------------------------------


def _truncate(text: str, limit: int = MAX_EXCERPT_CHARS) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: limit - 3].rstrip() + "..."


def _iter_body_lines_skipping_navigation(body: str) -> Iterator[tuple[str, bool]]:
    """Yield `(line, in_code_fence)` from `body`, skipping Related/Citations/Sources sections."""
    in_fence = False
    skip_level: int | None = None
    for raw_line in body.splitlines():
        if _FENCE_RE.match(raw_line):
            in_fence = not in_fence
            yield raw_line, True
            continue
        if in_fence:
            yield raw_line, True
            continue
        heading = _HEADING_RE.match(raw_line)
        if heading:
            level = len(heading.group(1))
            title = _MARKDOWN_ANCHOR.sub("", heading.group(2)).strip().casefold()
            if skip_level is not None and level <= skip_level:
                skip_level = None
            if title in _SKIP_SECTION_TITLES:
                skip_level = level
                continue
        if skip_level is not None:
            continue
        yield raw_line, False


def _strip_markdown_formatting(text: str) -> str:
    """Remove inline Markdown emphasis/backticks without stripping underscores inside identifiers."""
    cleaned = _MD_FENCE_CHARS_RE.sub("", text)
    cleaned = _MD_STAR_EMPH_RE.sub(r"\1", cleaned)
    return _MD_UNDER_EMPH_RE.sub(r"\1", cleaned)


def _strip_record_ids_and_links(text: str) -> str:
    """Strip markdown link targets and record citations while preserving visible claim text."""
    without_links = _MD_LINK_RE.sub(r"\1", text)
    without_ids = _ID.sub(" ", without_links)
    return _UNVERSIONED_RECORD_RE.sub(" ", without_ids)


def _clean_source_line(line: str) -> str:
    cleaned = _accept_tracked(line)
    cleaned = _MARKDOWN_ANCHOR.sub("", cleaned)
    cleaned = _MD_ROW_ID.sub("|", cleaned)
    return _normalize_spaced_identifiers(cleaned)


def _scan_cased_identifiers(line: str, *, include_hook_tails: bool = False) -> list[str]:
    """Extract original-cased concrete technical identifiers from one cleaned line.

    Reuses `hivegen.exact_index._EXACT_PATTERNS` and `_validate_match` so extraction semantics stay
    aligned with the shared exact-ID index, adding 2-segment `snake_case` tokens (such as
    `max_retries` or `order_id`) that appear in cards and source tables.
    """
    cleaned = _URL_ORIGIN.sub(" ", line)
    claimed: list[tuple[int, int]] = []
    tokens: list[str] = []

    for kind, pattern in _EXACT_PATTERNS:
        for match in pattern.finditer(cleaned):
            start, end = match.span()
            if any(start < c_end and end > c_start for c_start, c_end in claimed):
                continue
            raw_token = match.group().strip("`").rstrip(".,;:!?)")
            emitted = _validate_match(kind, raw_token)
            if not emitted:
                continue
            if kind == "long_all_caps" and not any(ch.isdigit() for ch in raw_token):
                continue
            claimed.append((start, end))
            tokens.append(raw_token)
            # For colon-delimited hooks (`A:B:C:Tail`), also emit original-cased tail on source side.
            if include_hook_tails and kind == "colon_hook" and len(emitted) > 1:
                tail = raw_token.split(":")[-1].strip()
                if tail and tail != raw_token:
                    tokens.append(tail)

    for match in _SNAKE_2_RE.finditer(cleaned):
        start, end = match.span()
        if any(start < c_end and end > c_start for c_start, c_end in claimed):
            continue
        raw_token = match.group().strip("`").rstrip(".,;:!?)")
        if len(raw_token) < 4 or sum(1 for ch in raw_token if ch.isalpha()) < 2:
            continue
        claimed.append((start, end))
        tokens.append(raw_token)

    return tokens


def _extract_card_identifiers(
    body: str,
    *,
    excluded_tokens: frozenset[str],
) -> list[tuple[str, str]]:
    """Return unique `(identifier, claim_excerpt)` pairs from a card body.

    Fenced code blocks are skipped on purpose: illustrative code and configuration examples carry
    placeholder names that would otherwise raise false-positive blocks. Only prose, lists and
    tables are gated.
    """
    seen: set[str] = set()
    found: list[tuple[str, str]] = []
    for raw_line, in_fence in _iter_body_lines_skipping_navigation(body):
        if in_fence:
            continue
        if _HEADING_RE.match(raw_line) or _TABLE_SEP_RE.match(raw_line):
            continue
        stripped = raw_line.strip()
        if not stripped:
            continue
        line = _accept_tracked(raw_line)
        line = _MARKDOWN_ANCHOR.sub("", line)
        line = _MD_ROW_ID.sub("|", line)
        line = _strip_record_ids_and_links(line)
        if not line.strip():
            continue
        excerpt = _truncate(_strip_markdown_formatting(line))
        scan_line = _TEMPLATE_PLACEHOLDER_RE.sub(" ", line)
        for token in _scan_cased_identifiers(scan_line):
            if token in seen or token in excluded_tokens:
                continue
            # Also skip colon-hook tails if the full hook was just emitted on the same line:
            # we check the concrete token directly, and avoid duplicate findings per card.
            seen.add(token)
            found.append((token, excerpt))
    return found


def _split_sentences(text: str) -> list[str]:
    """Split prose into sentences without breaking dotted identifiers, versions, or decimals."""
    collapsed = " ".join(text.split())
    if not collapsed:
        return []
    parts: list[str] = []
    start = 0
    length = len(collapsed)
    i = 0
    while i < length:
        ch = collapsed[i]
        if ch in ".!?":
            next_i = i + 1
            while next_i < length and collapsed[next_i] in "\"')]}":
                next_i += 1
            if next_i < length and collapsed[next_i].isspace():
                after_ws = next_i
                while after_ws < length and collapsed[after_ws].isspace():
                    after_ws += 1
                if after_ws < length and (
                    collapsed[after_ws].isupper()
                    or collapsed[after_ws].isdigit()
                    or collapsed[after_ws] in "`\"'(["
                ):
                    word_start = i
                    while word_start > start and not collapsed[word_start - 1].isspace():
                        word_start -= 1
                    word_before = collapsed[word_start : i + 1].strip("\"'([`").casefold()
                    prev_is_dot_ident = (
                        ch == "."
                        and i > 0
                        and i + 1 < length
                        and not collapsed[i + 1].isspace()
                    )
                    if not prev_is_dot_ident and word_before not in _ABBREVIATIONS:
                        segment = collapsed[start:next_i].strip()
                        if segment:
                            parts.append(segment)
                        start = after_ws
                        i = after_ws
                        continue
        i += 1
    tail = collapsed[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def _parse_markdown_table_row(line: str) -> list[str]:
    stripped = line.strip().removeprefix("|").removesuffix("|")
    return [_strip_markdown_formatting(cell).strip() for cell in stripped.split("|")]


def _format_table_row_sentence(headers: Sequence[str], cells: Sequence[str]) -> str:
    pairs: list[str] = []
    for idx, cell in enumerate(cells):
        if not cell:
            continue
        if idx < len(headers) and headers[idx]:
            pairs.append(f"{headers[idx]}: {cell}")
        else:
            pairs.append(cell)
    return "; ".join(pairs)


def _extract_card_claims(body: str) -> list[str]:
    """Split a card body into atomic factual claim strings for NLI Direction A."""
    claims: list[str] = []
    paragraph_lines: list[str] = []
    table_headers: list[str] = []
    in_table = False

    def flush_paragraph() -> None:
        if not paragraph_lines:
            return
        joined = " ".join(paragraph_lines)
        paragraph_lines.clear()
        cleaned = _strip_markdown_formatting(_strip_record_ids_and_links(joined))
        for sentence in _split_sentences(cleaned):
            if _is_substantive_claim(sentence):
                claims.append(sentence)

    for raw_line, in_fence in _iter_body_lines_skipping_navigation(body):
        if in_fence:
            flush_paragraph()
            in_table = False
            table_headers = []
            continue
        line = _MARKDOWN_ANCHOR.sub("", _accept_tracked(raw_line))
        stripped = line.strip()
        if not stripped:
            flush_paragraph()
            in_table = False
            table_headers = []
            continue
        if _HEADING_RE.match(stripped):
            flush_paragraph()
            in_table = False
            table_headers = []
            continue
        if stripped.startswith("|") and "|" in stripped[1:]:
            flush_paragraph()
            if _TABLE_SEP_RE.match(stripped):
                in_table = True
                continue
            cells = _parse_markdown_table_row(_MD_ROW_ID.sub("|", stripped))
            if not in_table and not table_headers:
                table_headers = cells
                continue
            row_text = _format_table_row_sentence(table_headers, cells)
            row_text = _strip_record_ids_and_links(row_text).strip()
            if _is_substantive_claim(row_text):
                claims.append(row_text)
            continue

        in_table = False
        table_headers = []

        if _BULLET_RE.match(line):
            flush_paragraph()
            content = _BULLET_RE.sub("", line).strip()
            if _is_pure_cross_link(content):
                continue
            cleaned = _strip_markdown_formatting(_strip_record_ids_and_links(content))
            for sentence in _split_sentences(cleaned):
                if _is_substantive_claim(sentence):
                    claims.append(sentence)
            continue

        paragraph_lines.append(stripped)

    flush_paragraph()
    return claims


def _is_pure_cross_link(raw_bullet: str) -> bool:
    """True when a bullet item is only a markdown cross-link or bare record citation."""
    candidate = raw_bullet.strip()
    return bool(_MD_LINK_RE.fullmatch(candidate) or _ID.fullmatch(candidate))


def _is_substantive_claim(text: str) -> bool:
    collapsed = " ".join(text.split())
    if len(collapsed) < 15:
        return False
    return len(_WORD_RE.findall(collapsed.casefold())) >= 3


# -- Cited source extraction (exact tokens, micro-premises, caveats) -----------------------------


def _split_enum_micro_premises(paragraph: str) -> list[str]:
    """Split a dense paragraph with sibling `UPPER_SNAKE` options into per-option micro-premises."""
    enums = set(_UPPER_SNAKE_RE.findall(paragraph))
    if len(enums) < 2:
        if len(paragraph) <= MAX_PREMISE_CHARS:
            return [paragraph]
        return [s for s in _split_sentences(paragraph) if s]

    micro: list[str] = []
    for sentence in _split_sentences(paragraph):
        if len(set(_UPPER_SNAKE_RE.findall(sentence))) >= 2 and ";" in sentence:
            for clause in sentence.split(";"):
                cleaned = clause.strip()
                if cleaned:
                    micro.append(cleaned)
        elif sentence:
            micro.append(sentence)
    return micro or [paragraph]


def _format_row_fields(fields: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key, value in fields.items():
        if value is None:
            continue
        k = _clean_source_line(str(key)).strip()
        v = _clean_source_line(str(value)).strip()
        if not v:
            continue
        parts.append(f"{k}: {v}" if k else v)
    return "; ".join(parts)


def _extract_version_content(
    version: Version,
    elements: Sequence[Element] | None = None,
) -> tuple[list[str], list[_SourcePremise], list[tuple[str, str]]]:
    """Return `(raw_text_chunks, micro_premises, caveats)` from one cited record version.

    Raw text chunks (the Exact-ID corpus) always cover the whole record. Premises and caveats cover
    only the cited `elements`, or the whole record when `elements` is None (an unanchored citation).
    """
    cite = version.cite
    scope_ids: frozenset[str] | None = None
    mined_body = version.body_text
    if elements is not None:
        ids = {str(e.anchor) for e in elements}
        for e in elements:
            ids.update(str(s["id"]) for s in version.subsections(str(e.anchor)))
        scope_ids = frozenset(ids)
        mined_body = "\n\n".join(
            version.section_text(str(e.anchor)) for e in elements if e.type == "section"
        )

    def in_scope(*keys: object) -> bool:
        return scope_ids is None or any(str(k) in scope_ids for k in keys if k)

    def row_in_scope(row: Mapping[str, Any]) -> bool:
        anchor = version.anchor_of(dict(row))
        return in_scope(anchor, anchor.rpartition(".r")[0], row.get("table"), row.get("section"))

    chunks: list[str] = []
    premises: list[_SourcePremise] = []
    caveats: list[tuple[str, str]] = []
    seen_premises: set[str] = set()

    def add_premise(text: str, parent: str | None = None) -> None:
        cleaned = " ".join(text.split())
        if len(cleaned) < 10:
            return
        key = cleaned.casefold()
        if key in seen_premises:
            return
        seen_premises.add(key)
        parent_clean = " ".join((parent or cleaned).split())
        premises.append(_SourcePremise(record_cite=cite, text=cleaned, parent_text=parent_clean))

    def mine_caveats(text: str) -> None:
        for sentence in _split_sentences(text):
            cleaned = " ".join(sentence.split())
            if len(cleaned) < 20 or len(_WORD_RE.findall(cleaned.casefold())) < 4:
                continue
            if _RAW_ROW_DUMP_RE.match(cleaned) or _is_verbless_title_heading(cleaned):
                continue
            if _CAVEAT_CUE_RE.search(cleaned):
                caveats.append((cite, cleaned))

    if version.kind == DOC:
        for section in version.listed("sections"):
            title = _clean_source_line(str(section.get("title") or "")).strip()
            if title:
                chunks.append(title)
        for table in version.listed("tables"):
            for col in table.get("columns") or ():
                col_text = _clean_source_line(str(col)).strip()
                if col_text:
                    chunks.append(col_text)
        for figure in version.listed("figures"):
            caption = _clean_source_line(str(figure.get("caption") or "")).strip()
            if caption:
                chunks.append(caption)
                if in_scope(figure.get("id"), figure.get("section")):
                    add_premise(caption)
            for item in figure.get("text") or ():
                fig_text = _clean_source_line(str(item)).strip()
                if fig_text:
                    chunks.append(fig_text)
        for anchor in version.header.get("anchors") or ():
            if isinstance(anchor, str) and anchor.strip():
                chunks.append(anchor.strip())

        body = _clean_source_line(version.body_text)
        if body:
            chunks.append(body)
        mined = _clean_source_line(mined_body)
        if mined:
            paragraph_lines: list[str] = []
            table_headers: list[str] = []
            table_rows_buf: list[str] = []
            in_table = False

            def flush_doc_table() -> None:
                if not table_rows_buf:
                    return
                table_parent = "\n".join(table_rows_buf)[:2000]
                for row_sentence in table_rows_buf:
                    add_premise(row_sentence, parent=table_parent)
                    mine_caveats(row_sentence)
                table_rows_buf.clear()

            def flush_doc_para() -> None:
                if not paragraph_lines:
                    return
                para = _strip_markdown_formatting(" ".join(paragraph_lines)).strip()
                paragraph_lines.clear()
                if not para:
                    return
                for micro in _split_enum_micro_premises(para):
                    add_premise(micro, parent=para)
                mine_caveats(para)

            for raw_line in mined.splitlines():
                stripped = raw_line.strip()
                if not stripped or stripped.startswith(_FIGURE_OCR_PREFIXES):
                    flush_doc_para()
                    flush_doc_table()
                    in_table = False
                    table_headers = []
                    continue
                if _HEADING_RE.match(stripped):
                    flush_doc_para()
                    flush_doc_table()
                    in_table = False
                    table_headers = []
                    continue
                if stripped.startswith("|") and "|" in stripped[1:]:
                    flush_doc_para()
                    if _TABLE_SEP_RE.match(stripped):
                        in_table = True
                        continue
                    cells = _parse_markdown_table_row(stripped)
                    if not in_table and not table_headers:
                        table_headers = cells
                        continue
                    row_sentence = _format_table_row_sentence(table_headers, cells)
                    if row_sentence:
                        table_rows_buf.append(row_sentence)
                    continue

                flush_doc_table()
                in_table = False
                table_headers = []

                if _BULLET_RE.match(raw_line):
                    flush_doc_para()
                    item = _strip_markdown_formatting(_BULLET_RE.sub("", raw_line)).strip()
                    if item:
                        for micro in _split_enum_micro_premises(item):
                            add_premise(micro, parent=item)
                        mine_caveats(item)
                    continue
                paragraph_lines.append(stripped)

            flush_doc_para()
            flush_doc_table()

        for row in version.rows:
            fields = row.get("fields")
            if isinstance(fields, Mapping):
                row_text = _format_row_fields(fields)
                if row_text:
                    chunks.append(row_text)
                    if row_in_scope(row):
                        add_premise(row_text)
                        mine_caveats(row_text)

    elif version.kind == DIAGRAM:
        for node in version.listed("nodes"):
            label = _clean_source_line(str(node.get("label") or "")).strip()
            details = [
                _clean_source_line(str(d)).strip() for d in (node.get("detail") or ()) if str(d).strip()
            ]
            combined = "; ".join([label, *details]) if label else "; ".join(details)
            if combined:
                chunks.append(combined)
                if in_scope(node.get("id")):
                    add_premise(combined)
                    mine_caveats(combined)
        for raw_edge in version.listed("edges"):
            edge = version.edge(raw_edge)
            edge_label = _clean_source_line(str(edge.get("label") or "")).strip()
            from_lbl = _clean_source_line(str(edge.get("from_label") or "")).strip()
            to_lbl = _clean_source_line(str(edge.get("to_label") or "")).strip()
            text = f"{from_lbl} -> {to_lbl}" + (f": {edge_label}" if edge_label else "")
            if text.strip(" ->:"):
                chunks.append(text)
                if in_scope(raw_edge.get("id")):
                    add_premise(text)
                    mine_caveats(text)
        for lbl in version.listed("labels"):
            lbl_text = _clean_source_line(str(lbl.get("text") or "")).strip()
            if lbl_text:
                chunks.append(lbl_text)
                if in_scope(lbl.get("id")):
                    add_premise(lbl_text)
                    mine_caveats(lbl_text)
        for drow in version.listed("rows"):
            cells = [
                _clean_source_line(str(cell)).strip()
                for cell in (drow.get("cells") or ())
                if str(cell).strip()
            ]
            if cells:
                joined = "; ".join(cells)
                chunks.append(joined)
                if in_scope(drow.get("id")):
                    add_premise(joined)
                    mine_caveats(joined)

    else:
        # Mapping or table sheet record.
        for sheet in version.listed("sheets"):
            name = _clean_source_line(str(sheet.get("name") or "")).strip()
            if name:
                chunks.append(name)
        for row in version.rows:
            fields = row.get("fields")
            if isinstance(fields, Mapping):
                row_text = _format_row_fields(fields)
                if row_text:
                    chunks.append(row_text)
                    if row_in_scope(row):
                        add_premise(row_text)
                        mine_caveats(row_text)
            for comment in row.get("comments") or ():
                if isinstance(comment, Mapping):
                    ctext = _clean_source_line(str(comment.get("text") or "")).strip()
                    if ctext:
                        chunks.append(ctext)
                        if row_in_scope(row):
                            add_premise(ctext)
                            mine_caveats(ctext)
            links = row.get("links")
            if isinstance(links, Mapping):
                for val in links.values():
                    ltext = _clean_source_line(str(val or "")).strip()
                    if ltext:
                        chunks.append(ltext)
        for note in version.listed("notes"):
            ntext = _clean_source_line(str(note.get("text") or "")).strip()
            if ntext:
                chunks.append(ntext)
                if in_scope(version.anchor_of(note), note.get("sheet")):
                    add_premise(ntext)
                    mine_caveats(ntext)

    return chunks, premises, caveats


def _build_source_corpus(
    versions: Sequence[Version],
    scopes: Mapping[str, Sequence[Element] | None],
) -> _SourceCorpus:
    all_chunks: list[str] = []
    all_premises: list[_SourcePremise] = []
    all_caveats: list[tuple[str, str]] = []
    seen_caveats: set[str] = set()
    exact_tokens_cased: set[str] = set()

    for version in versions:
        chunks, premises, caveats = _extract_version_content(version, scopes.get(version.cite))
        all_chunks.extend(chunks)
        all_premises.extend(premises)
        for record_cite, caveat in caveats:
            key = caveat.casefold()
            if key not in seen_caveats and len(all_caveats) < MAX_CAVEATS_PER_CARD:
                seen_caveats.add(key)
                all_caveats.append((record_cite, caveat))

    normalized_lines: list[str] = []
    cell_segments: list[str] = []
    collapsed_segments: list[str] = []
    for chunk in all_chunks:
        for line in chunk.splitlines():
            if not line.strip():
                continue
            for token in _scan_cased_identifiers(line, include_hook_tails=True):
                exact_tokens_cased.add(token)
            # Strip URL origins and backticks so case-exact boundary matching sees clean tokens.
            norm_line = _URL_ORIGIN.sub(" ", line).replace("`", " ")
            normalized_lines.append(norm_line)
            if "|" not in norm_line:
                continue
            for part in norm_line.split("|"):
                seg = part.strip()
                if not seg:
                    continue
                cell_segments.append(seg)
                collapsed_segments.append(_HORIZONTAL_WS_RE.sub("", seg))

    return _SourceCorpus(
        cited_cites=tuple(v.cite for v in versions),
        exact_tokens_cased=frozenset(exact_tokens_cased),
        normalized_text="\n".join(normalized_lines),
        cell_text="\n".join(cell_segments),
        collapsed_text="\n".join(collapsed_segments),
        premises=tuple(all_premises),
        caveats=tuple(all_caveats),
    )


def _is_verbless_title_heading(text: str) -> bool:
    """True when `text` is a short title-case heading or label with no clause or verb."""
    stripped = text.strip()
    if not stripped or len(stripped) > 120 or ";" in stripped or stripped[-1] in ".!?":
        return False
    if _CLAUSE_VERB_RE.search(stripped) or _ADMONITION_CUE_RE.search(stripped):
        return False
    words = _ALPHA_WORD_RE.findall(stripped)
    if len(words) < 2 or len(words) > 12:
        return False
    content_words = [w for w in words if w.casefold() not in _TITLE_MINOR_WORDS]
    if not content_words or all(w.isupper() and len(w) > 1 for w in content_words):
        return False
    return all(w[0].isupper() for w in content_words)


def _identifier_boundary_pattern(token: str, *, allow_spaces: bool = False) -> str:
    body = r"[ \t]*".join(re.escape(ch) for ch in token) if allow_spaces else re.escape(token)
    if "/" in token:
        prefix = r"(?:/[A-Za-z0-9_.-]+)?" if token.startswith("/api/") else ""
        return rf"(?<![A-Za-z0-9_.:/-]){prefix}{body}(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_-])"
    if "." in token:
        return rf"(?<![A-Za-z0-9_.:/-]){body}(?![A-Za-z0-9_/-])"
    if ":" in token:
        return r"(?<![A-Za-z0-9_:])" + body + r"(?![A-Za-z0-9_:])"
    return rf"(?<![A-Za-z0-9_]){body}(?![A-Za-z0-9_])"


def _identifier_exists_in_source(token: str, source: _SourceCorpus) -> bool:
    """Case-exact check that `token` exists in `source` with strict identifier boundaries."""
    if token in source.exact_tokens_cased:
        return True
    if re.search(_identifier_boundary_pattern(token), source.normalized_text) is not None:
        return True
    if not any(ch.isspace() for ch in token) and token in source.collapsed_text:
        spaced_pattern = _identifier_boundary_pattern(token, allow_spaces=True)
        if not any(ch in token for ch in (":", ".", "_", "/")):
            spaced_pattern = r"(?<=[:./])" + spaced_pattern
        return re.search(spaced_pattern, source.cell_text) is not None
    return False


# -- Lightweight BM25 + exact-ID passage matcher -------------------------------------------------


def _tokenize_for_bm25(text: str) -> tuple[list[str], frozenset[str]]:
    words = [w for w in _WORD_RE.findall(text.casefold()) if w not in _BM25_STOPWORDS]
    exact = set(extract_exact_identifiers(text))
    for match in _SNAKE_2_RE.findall(text):
        exact.add(match.casefold())
    return words, frozenset(exact)


@dataclass(frozen=True)
class _Bm25Index:
    """Passage tokens and document frequencies, computed once and queried per claim."""

    doc_tokens: tuple[tuple[Counter[str], int, frozenset[str]], ...]
    df: Counter[str]
    avgdl: float


def _build_bm25_index(passages: Sequence[str]) -> _Bm25Index:
    doc_tokens: list[tuple[Counter[str], int, frozenset[str]]] = []
    df: Counter[str] = Counter()
    total_len = 0
    for passage in passages:
        words, exact = _tokenize_for_bm25(passage)
        counts = Counter(words)
        doc_tokens.append((counts, len(words), exact))
        total_len += len(words)
        for term in counts:
            df[term] += 1
    avgdl = max(1.0, total_len / len(passages)) if passages else 1.0
    return _Bm25Index(tuple(doc_tokens), df, avgdl)


def _rank_texts(query: str, index: _Bm25Index, *, top_k: int) -> list[tuple[int, float]]:
    """Return `(index, score)` for up to `top_k` best matching passages."""
    doc_tokens = index.doc_tokens
    if not doc_tokens:
        return []
    q_words, q_exact = _tokenize_for_bm25(query)
    if not q_words and not q_exact:
        return [(0, 0.0)]

    df = index.df
    n_docs = len(doc_tokens)
    avgdl = index.avgdl
    k1, b = 1.2, 0.75
    q_unique = list(dict.fromkeys(q_words))

    scored: list[tuple[int, float]] = []
    for idx, (counts, doc_len, exact) in enumerate(doc_tokens):
        score = 0.0
        for term in q_unique:
            tf = counts.get(term, 0)
            if tf <= 0:
                continue
            idf = math.log(1.0 + (n_docs - df[term] + 0.5) / (df[term] + 0.5))
            denom = tf + k1 * (1.0 - b + b * (doc_len / avgdl))
            score += idf * ((tf * (k1 + 1.0)) / denom)
        if q_exact and exact:
            score += 3.0 * len(q_exact & exact)
        scored.append((idx, score))

    scored.sort(key=lambda item: (-item[1], item[0]))
    top_score = scored[0][1]
    if top_score <= 0.0:
        return [(0, 0.0)]
    selected: list[tuple[int, float]] = [scored[0]]
    for idx, score in scored[1:top_k]:
        if score >= top_score * 0.60 and score > 0.0:
            selected.append((idx, score))
    return selected


# -- Targeted enum-default guardrail (Benchmark 4B mitigation) -----------------------------------


def _clause_binds_modifier(clause: str, modifier_pattern: re.Pattern[str], enum_token: str) -> bool:
    """True when `clause` directly binds `modifier_pattern` to `enum_token` without negation."""
    for subclause in _SUBCLAUSE_SPLIT_RE.split(clause):
        if enum_token not in subclause:
            continue
        enum_matches = [
            (m.start(), m.end(), m.group()) for m in _UPPER_SNAKE_RE.finditer(subclause)
        ]
        if not any(tok == enum_token for _, _, tok in enum_matches):
            continue
        for mod_match in modifier_pattern.finditer(subclause):
            window_start = max(0, mod_match.start() - 24)
            window_end = min(len(subclause), mod_match.end() + 24)
            if _NEGATED_MODIFIER_RE.search(subclause[window_start:window_end]):
                continue
            mod_pos = mod_match.start()
            nearest = min(
                enum_matches,
                key=lambda item: min(abs(item[0] - mod_pos), abs(item[1] - mod_pos)),
            )
            if nearest[2] == enum_token:
                return True
    return False


def check_enum_default_guardrail(
    claim: str,
    source_text: str,
) -> list[tuple[str, list[str], str]]:
    """Detect claims asserting `default` / `only` / `always` on an enum when a sibling enum
    shares the source premise and the source does not bind that modifier to the claimed enum.

    Returns a list of `(claimed_enum, sibling_enums, modifier_kind)` warnings.
    """
    claim_enums = list(dict.fromkeys(_UPPER_SNAKE_RE.findall(claim)))
    if not claim_enums:
        return []
    active_modifiers = [
        (name, pat) for name, pat in _ENUM_MODIFIER_PATTERNS if pat.search(claim)
    ]
    if not active_modifiers:
        return []
    source_enums = list(dict.fromkeys(_UPPER_SNAKE_RE.findall(source_text)))
    if len(source_enums) < 2:
        return []

    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(source_text) if c.strip()]
    warnings: list[tuple[str, list[str], str]] = []
    for enum_token in claim_enums:
        if enum_token not in source_enums:
            continue
        siblings = [tok for tok in source_enums if tok != enum_token]
        if not siblings:
            continue
        for mod_name, mod_pat in active_modifiers:
            bound = any(_clause_binds_modifier(clause, mod_pat, enum_token) for clause in clauses)
            if not bound:
                warnings.append((enum_token, siblings, mod_name))
                break
    return warnings


# -- Card passages for Direction B (Dropped-Caveat Audit) ----------------------------------------


def _extract_card_passages(body: str) -> list[str]:
    """Build concise card passages for matching raw source caveats."""
    claims = _extract_card_claims(body)
    if claims:
        return claims
    cleaned = _strip_markdown_formatting(_strip_record_ids_and_links(_accept_tracked(body)))
    collapsed = " ".join(cleaned.split())
    return [collapsed[:MAX_PREMISE_CHARS]] if collapsed else []


def _match_card_passage_for_caveat(
    caveat: str,
    card_passages: Sequence[str],
    passage_index: _Bm25Index,
    body: str,
) -> str:
    if not card_passages:
        cleaned = _strip_markdown_formatting(_strip_record_ids_and_links(_accept_tracked(body)))
        return " ".join(cleaned.split())[:MAX_PREMISE_CHARS]
    ranked = _rank_texts(caveat, passage_index, top_k=2)
    chosen = [card_passages[idx] for idx, _ in ranked]
    joined = " ".join(chosen)
    return joined[:MAX_PREMISE_CHARS]


# -- Main verification entry point ---------------------------------------------------------------


def _run_nli_batched(
    verifier: NliVerifier,
    pairs: Sequence[tuple[str, str]],
) -> list[NliScore]:
    scores: list[NliScore] = []
    for start in range(0, len(pairs), NLI_BATCH_SIZE):
        batch = pairs[start : start + NLI_BATCH_SIZE]
        batch_scores = verifier.verify(batch)
        if len(batch_scores) != len(batch):
            raise RuntimeError(
                f"NLI verifier returned {len(batch_scores)} scores for {len(batch)} pair(s)"
            )
        scores.extend(batch_scores)
    return scores


def _require_shared_records(root: Path, resolved_records: Path | None) -> None:
    if resolved_records is None:
        raise VerifyError(
            f"shared records folder {str(root / _SOURCES)!r} does not exist; "
            "pass --records DIR to name the shared records folder"
        )
    try:
        require_shared_records(resolved_records, "--records")
    except ValueError as error:
        raise VerifyError(str(error)) from error


def _with_decision(finding: dict[str, Any], decision_id: str | None) -> dict[str, Any]:
    if decision_id is not None:
        finding["decision_id"] = decision_id
    return finding


def _find_in_libraries(libraries: Sequence[Library], record_id: RecordId) -> Version:
    """Resolve `record_id` from the first library holding that exact version, else first holding it."""
    first_error: Exception | None = None
    fallback: Library | None = None
    for library in libraries:
        try:
            versions = library.versions(record_id)
        except RecordError as error:
            if first_error is None:
                first_error = error
            continue
        if not versions:
            continue
        if any(v.version == record_id.version for v in versions):
            return library.find(record_id)
        if fallback is None:
            fallback = library
    if fallback is not None:
        return fallback.find(record_id)
    if first_error is not None:
        raise first_error
    raise Unresolved(f"there is no record {record_id.record}")


def _has_any_version(libraries: Sequence[Library], record_id: RecordId) -> bool:
    for library in libraries:
        try:
            if library.versions(record_id):
                return True
        except RecordError:
            return True
    return False


def verify_targets(
    targets: Sequence[VerificationTarget],
    *,
    all_card_ids: frozenset[str] = frozenset(),
    resolved_verifier: ResolvedVerifier | None = None,
    verifier_mode: str = "auto",
    on_missing_record: Callable[[RecordId], None] | None = None,
) -> dict[str, Any]:
    """Run Exact-ID Existence Gate and optional NLI checks across card targets (100% read-only)."""
    findings: list[dict[str, Any]] = []
    cards_checked = 0
    cards_without_citations = 0
    cards_skipped_unresolved = 0

    active_verifier = resolved_verifier.verifier if resolved_verifier is not None else None
    verifier_label = resolved_verifier.label if resolved_verifier is not None else "none"
    verifier_note = resolved_verifier.note if resolved_verifier is not None else ""
    fallback_errors = resolved_verifier.fallback_errors if resolved_verifier is not None else ()

    pending_claims: list[_PendingClaimPair] = []
    pending_caveats: list[_PendingCaveatPair] = []
    claim_sources: dict[tuple[int, int], _SourcePremise] = {}

    for target_index, target in enumerate(targets):
        refs, unverified_source_count, malformed_refs = _card_source_refs(target.front)
        seen_ref_keys = {(rid.cite, rid.anchor) for _, rid in refs}
        for raw_extra in target.extra_refs:
            cleaned_extra = raw_extra.strip()
            if not cleaned_extra:
                continue
            extra_id = parse_id(cleaned_extra)
            if extra_id is None:
                malformed_refs.append(cleaned_extra)
                continue
            key = (extra_id.cite, extra_id.anchor)
            if key not in seen_ref_keys:
                seen_ref_keys.add(key)
                refs.append((cleaned_extra, extra_id))

        if not refs and not malformed_refs:
            cards_without_citations += 1
            continue
        unresolved_record_count = len(malformed_refs)
        for malformed_ref in malformed_refs:
            findings.append(_with_decision({
                "severity": "warn",
                "kind": "unresolved_citation",
                "card_id": target.card_id,
                "ref": malformed_ref,
                "reason": "not a valid versioned record id",
                "cited_records": [r[0] for r in refs],
                "message": (
                    f"Card {target.card_id!r} cites {malformed_ref!r} which is not a valid record id"
                ),
            }, target.decision_id))

        resolved_versions: list[Version] = []
        scopes: dict[str, list[Element] | None] = {}
        for raw_ref, record_id in refs:
            version: Version | None = None
            element: Element | None = None
            try:
                version = _find_in_libraries(target.libraries, record_id)
                if record_id.anchor is not None:
                    element = version.element(record_id.anchor)
            except (Unresolved, RecordError) as error:
                if (
                    on_missing_record is not None
                    and isinstance(error, Unresolved)
                    and not _has_any_version(target.libraries, record_id)
                ):
                    on_missing_record(record_id)
                findings.append(_with_decision({
                    "severity": "warn",
                    "kind": "unresolved_citation",
                    "card_id": target.card_id,
                    "ref": raw_ref,
                    "reason": str(error),
                    "cited_records": [r[0] for r in refs],
                    "message": (
                        f"Card {target.card_id!r} cites {raw_ref!r} which could not be resolved: "
                        f"{error}"
                    ),
                }, target.decision_id))
            if version is None:
                unresolved_record_count += 1
                continue
            scoped = [] if element is None else [element]
            if version.cite not in scopes:
                resolved_versions.append(version)
                scopes[version.cite] = None if record_id.anchor is None else scoped
            elif record_id.anchor is None:
                scopes[version.cite] = None
            elif (existing := scopes[version.cite]) is not None:
                existing.extend(scoped)

        if not resolved_versions:
            cards_skipped_unresolved += 1
            continue

        unverified_total = unverified_source_count + unresolved_record_count
        has_partial_sources = unverified_total > 0

        cards_checked += 1
        source = _build_source_corpus(resolved_versions, scopes)
        cited_cites_list = list(source.cited_cites)

        # Check 1: Deterministic Exact-ID Existence Gate (always runs, 0 ML required).
        excluded: set[str] = set(all_card_ids)
        for v in resolved_versions:
            excluded.add(v.cite)
            excluded.add(v.record)
            excluded.add(v.location.name)
        for raw_ref, rid in refs:
            excluded.add(raw_ref)
            excluded.add(rid.cite)
            excluded.add(rid.record)
            excluded.add(rid.name)

        for token, excerpt in _extract_card_identifiers(
            target.body, excluded_tokens=frozenset(excluded)
        ):
            if not _identifier_exists_in_source(token, source):
                exact_finding: dict[str, Any] = {
                    "severity": "warn" if has_partial_sources else "block",
                    "kind": "exact_id_missing",
                    "card_id": target.card_id,
                    "identifier": token,
                    "claim_excerpt": excerpt,
                    "cited_records": cited_cites_list,
                    "message": (
                        f"Identifier {token!r} on card {target.card_id!r} is absent from cited "
                        f"source records ({', '.join(cited_cites_list)})"
                        + (
                            f" ({unverified_total} cited source(s) not verified)"
                            if has_partial_sources
                            else ""
                        )
                    ),
                }
                if has_partial_sources:
                    exact_finding["partial_sources"] = True
                findings.append(_with_decision(exact_finding, target.decision_id))

        # Queue Check 2 NLI pairs when a verifier is active.
        if active_verifier is not None and source.premises:
            premise_index = _build_bm25_index([p.text for p in source.premises])
            claims = _extract_card_claims(target.body)
            for claim_idx, claim in enumerate(claims):
                ranked = _rank_texts(claim, premise_index, top_k=TOP_PREMISES_PER_CLAIM)
                top_premise = source.premises[ranked[0][0]]
                claim_sources[(target_index, claim_idx)] = top_premise
                for prem_idx, _ in ranked:
                    pending_claims.append(
                        _PendingClaimPair(
                            target_index=target_index,
                            card_id=target.card_id,
                            cited_records=source.cited_cites,
                            claim_index=claim_idx,
                            claim_text=claim,
                            premise=source.premises[prem_idx],
                            partial_sources=has_partial_sources,
                            unverified_sources=unverified_total,
                            hybrid_card=unverified_source_count > 0,
                            decision_id=target.decision_id,
                        )
                    )

            if source.caveats:
                card_passages = _extract_card_passages(target.body)
                passage_index = _build_bm25_index(card_passages)
                for record_cite, caveat in source.caveats:
                    matched_passage = _match_card_passage_for_caveat(
                        caveat, card_passages, passage_index, target.body
                    )
                    if matched_passage:
                        pending_caveats.append(
                            _PendingCaveatPair(
                                target_index=target_index,
                                card_id=target.card_id,
                                cited_records=source.cited_cites,
                                source_record=record_cite,
                                caveat_text=caveat,
                                card_passage=matched_passage,
                                decision_id=target.decision_id,
                            )
                        )

    # Execute Check 2 NLI scoring in batches when a verifier is active.
    if active_verifier is not None and (pending_claims or pending_caveats):
        all_pairs: list[tuple[str, str]] = [
            (item.premise.text, item.claim_text) for item in pending_claims
        ] + [(item.card_passage, item.caveat_text) for item in pending_caveats]
        try:
            all_scores = _run_nli_batched(active_verifier, all_pairs)
        except Exception as error:
            if fallback_errors and isinstance(error, fallback_errors):
                note_msg = f"fell back from {verifier_label}: {error}"
                verifier_note = f"{verifier_note}; {note_msg}" if verifier_note else note_msg
                verifier_label = "none"
                all_scores = []
            else:
                raise

        if all_scores:
            claim_scores = all_scores[: len(pending_claims)]
            caveat_scores = all_scores[len(pending_claims) :]

            # Group Direction A scores by `(target_index, claim_index)`.
            grouped: dict[
                tuple[int, int], list[tuple[_PendingClaimPair, NliScore]]
            ] = {}
            for item, score in zip(pending_claims, claim_scores, strict=True):
                grouped.setdefault((item.target_index, item.claim_index), []).append((item, score))

            for (target_index, claim_idx), scored_list in grouped.items():
                sample = scored_list[0][0]
                card_id = sample.card_id
                is_three_class = any(sc.contradiction is not None for _, sc in scored_list)
                backend_type = "3-class" if is_three_class else "binary"
                best_ent_item, best_ent_score = max(
                    scored_list, key=lambda pair: pair[1].entailment
                )
                blocked_by_contradiction = False

                if is_three_class:
                    three_class_pairs = [
                        (it, sc) for it, sc in scored_list if sc.contradiction is not None
                    ]
                    best_con_item, best_con_score = max(
                        three_class_pairs,
                        key=lambda pair: float(pair[1].contradiction or 0.0),
                    )
                    if (
                        best_con_score.contradiction is not None
                        and best_con_score.contradiction >= CONTRADICTION_BLOCK_THRESHOLD
                        and best_ent_score.entailment < ENTAILMENT_THREE_CLASS_THRESHOLD
                    ):
                        blocked_by_contradiction = not sample.hybrid_card
                        contradiction_finding: dict[str, Any] = {
                            "severity": "warn" if sample.hybrid_card else "block",
                            "kind": "nli_contradiction",
                            "card_id": card_id,
                            "claim_excerpt": _truncate(sample.claim_text),
                            "premise_excerpt": _truncate(best_con_item.premise.text),
                            "source_record": best_con_item.premise.record_cite,
                            "cited_records": list(sample.cited_records),
                            "scores": best_con_score.to_dict(),
                            "backend_type": backend_type,
                            "message": (
                                f"Card {card_id!r} contradicts cited source "
                                f"{best_con_item.premise.record_cite} "
                                f"(contradiction={best_con_score.contradiction:.2f})"
                                + (
                                    f" ({sample.unverified_sources} cited source(s) not verified)"
                                    if sample.hybrid_card
                                    else ""
                                )
                            ),
                        }
                        if sample.hybrid_card:
                            contradiction_finding["partial_sources"] = True
                        findings.append(_with_decision(contradiction_finding, sample.decision_id))
                else:
                    # 2-class binary backend: NEVER emit a blocking nli_contradiction.
                    if best_ent_score.entailment < ENTAILMENT_BINARY_THRESHOLD:
                        not_entailed_finding: dict[str, Any] = {
                            "severity": "warn",
                            "kind": "nli_not_entailed",
                            "card_id": card_id,
                            "claim_excerpt": _truncate(sample.claim_text),
                            "premise_excerpt": _truncate(best_ent_item.premise.text),
                            "source_record": best_ent_item.premise.record_cite,
                            "cited_records": list(sample.cited_records),
                            "scores": best_ent_score.to_dict(),
                            "backend_type": backend_type,
                            "message": (
                                f"Claim on card {card_id!r} was not entailed by cited source "
                                f"{best_ent_item.premise.record_cite} under binary NLI "
                                f"(entailment={best_ent_score.entailment:.2f}; binary backend "
                                "cannot distinguish contradiction from neutral)"
                            ),
                        }
                        if sample.partial_sources:
                            not_entailed_finding["partial_sources"] = True
                        findings.append(_with_decision(not_entailed_finding, sample.decision_id))

                # Targeted enum-default guardrail (catches swapped enum defaults that NLI misses).
                if not blocked_by_contradiction:
                    guard_premise = claim_sources.get(
                        (target_index, claim_idx), best_ent_item.premise
                    )
                    for enum_tok, siblings, mod_name in check_enum_default_guardrail(
                        sample.claim_text, guard_premise.parent_text
                    ):
                        findings.append(_with_decision({
                            "severity": "warn",
                            "kind": "enum_default_check",
                            "card_id": card_id,
                            "identifier": enum_tok,
                            "sibling_identifiers": siblings,
                            "modifier": mod_name,
                            "claim_excerpt": _truncate(sample.claim_text),
                            "premise_excerpt": _truncate(guard_premise.parent_text),
                            "source_record": guard_premise.record_cite,
                            "cited_records": list(sample.cited_records),
                            "message": (
                                f"Card {card_id!r} asserts {mod_name!r} for {enum_tok!r}, but "
                                f"source {guard_premise.record_cite} lists sibling enum(s) "
                                f"{', '.join(siblings)} without binding {mod_name!r} to {enum_tok!r}"
                            ),
                        }, sample.decision_id))

            # Direction B: Dropped-caveat warnings (NEVER blocking).
            for caveat_item, score in zip(pending_caveats, caveat_scores, strict=True):
                is_three_class = score.contradiction is not None
                if score.entailment < DROPPED_CAVEAT_THRESHOLD:
                    findings.append(_with_decision({
                        "severity": "warn",
                        "kind": "dropped_caveat",
                        "card_id": caveat_item.card_id,
                        "caveat": _truncate(caveat_item.caveat_text),
                        "matched_card_excerpt": _truncate(caveat_item.card_passage),
                        "source_record": caveat_item.source_record,
                        "cited_records": list(caveat_item.cited_records),
                        "scores": score.to_dict(),
                        "backend_type": "3-class" if is_three_class else "binary",
                        "message": (
                            f"Caveat from {caveat_item.source_record} may be omitted on card "
                            f"{caveat_item.card_id!r} (entailment={score.entailment:.2f})"
                        ),
                    }, caveat_item.decision_id))

    counts_by_kind = {kind: 0 for kind in _FINDING_KINDS}
    blocking_count = 0
    warning_count = 0
    for finding in findings:
        kind = str(finding["kind"])
        counts_by_kind[kind] = counts_by_kind.get(kind, 0) + 1
        if finding["severity"] == "block":
            blocking_count += 1
        else:
            warning_count += 1

    return {
        "verifier": verifier_label,
        "verifier_mode": verifier_mode,
        "verifier_note": verifier_note,
        "cards_total": len(targets),
        "cards_checked": cards_checked,
        "cards_without_citations": cards_without_citations,
        "cards_skipped_unresolved": cards_skipped_unresolved,
        "blocking_count": blocking_count,
        "warning_count": warning_count,
        "counts_by_kind": counts_by_kind,
        "findings": findings,
    }


def verify_corpus_cards(
    corpus_root: str | Path,
    *,
    records_dir: str | Path | None = None,
    cards: Sequence[str] | None = None,
    prefix: str | None = None,
    resolved_verifier: ResolvedVerifier | None = None,
    verifier_mode: str = "auto",
) -> dict[str, Any]:
    """Verify corpus cards against their cited raw source records (100% read-only)."""
    root = _require_existing_dir(corpus_root, "corpus_root")
    resolved_records: Path | None
    if records_dir is not None:
        resolved_records = _require_existing_dir(records_dir, "--records")
    else:
        default_sources = root / _SOURCES
        resolved_records = default_sources.resolve() if default_sources.is_dir() else None

    all_cards = _discover_cards(root)
    if not all_cards:
        raise VerifyError(
            f"corpus {str(corpus_root)!r} holds no cards under {_CONCEPTS}/ or {_CLIENTS}/"
        )
    all_card_ids = frozenset(card.id for card in all_cards)
    selected_cards = _filter_cards(all_cards, cards=cards, prefix=prefix)
    if not selected_cards:
        raise VerifyError(f"no card matches --prefix {prefix!r}")

    clients_dir = root / _CLIENTS
    clients_arg: Path | str = clients_dir.resolve() if clients_dir.is_dir() else ""
    shared_arg: Path | str = resolved_records if resolved_records is not None else ""
    libraries: dict[str | None, Library] = {}
    targets: list[VerificationTarget] = []
    for card in selected_cards:
        if card.client not in libraries:
            libraries[card.client] = Library(record_roots(shared_arg, clients_arg, card.client))
        targets.append(
            VerificationTarget(
                card_id=card.id,
                body=card.body,
                front=card.front,
                libraries=(libraries[card.client],),
            )
        )

    report = verify_targets(
        targets,
        all_card_ids=all_card_ids,
        resolved_verifier=resolved_verifier,
        verifier_mode=verifier_mode,
        on_missing_record=lambda _rid: _require_shared_records(root, resolved_records),
    )
    return {
        "corpus": str(root),
        "records_dir": str(resolved_records) if resolved_records is not None else None,
        **report,
    }


def format_verify_report(report: Mapping[str, Any]) -> str:
    """Render a concise plain-text report for CLI output without `--json`."""
    lines: list[str] = []
    for finding in report.get("findings") or ():
        tag = "BLOCK" if finding.get("severity") == "block" else "WARN"
        lines.append(f"{tag} [{finding.get('kind')}] {finding.get('message')}")
    note = str(report.get("verifier_note") or "").strip()
    note_suffix = f" ({note})" if note else ""
    lines.append(
        f"verify-cards: {report.get('cards_checked', 0)} checked, "
        f"{report.get('cards_without_citations', 0)} without citations, "
        f"{report.get('cards_skipped_unresolved', 0)} skipped unresolved, "
        f"{report.get('blocking_count', 0)} blocking, "
        f"{report.get('warning_count', 0)} warnings, "
        f"verifier={report.get('verifier', 'none')}{note_suffix}"
    )
    return "\n".join(lines)
