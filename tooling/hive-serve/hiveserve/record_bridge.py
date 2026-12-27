"""Card-to-record bridge: bounded plain-text `Available source records` notice for `get_card`.

Mirrors `hiveserve/assets.py`'s `available_card_assets` / `format_available_assets_notice` for
cited source records (`RECORDS_DIR` and per-client records under `CLIENTS_DIR`).

Security and isolation invariants:
- Strictly gated on `RECORDS_DIR` being configured or client records present under `CLIENTS_DIR`
  for a `clients/<client>/...` card. When disabled or when no cited record resolves, `get_card`
  output is byte-for-byte unchanged.
- Client scope uses `client_of_id(card_id)` and `hivegen.records.record_roots`: a shared card may
  advertise only shared records; a client card may advertise shared records plus that exact
  client's records. Missing or out-of-scope record ids are silently omitted (fail-closed).
- Reads precomputed `anchors` and `text_bytes` from `record.yaml` when present, falling back to a
  stat-keyed LRU cache over `text.md` (with YAML frontmatter, `{#anchor}` syntax, and raw figure
  OCR lines strictly stripped) for older records lacking those fields.
"""
from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from hivegen.records import (
    DIAGRAM,
    DOC,
    ROWS,
    TEXT,
    Library,
    RecordError,
    Unresolved,
    Version,
    extract_record_anchors,
    parse_id,
    record_roots,
    strip_frontmatter,
)

from hiveserve.resolver import client_of_id

DEFAULT_RECORD_NOTICE_MAX_BYTES = 2500
MAX_NOTICE_RECORDS = 12
MAX_NOTICE_SECTIONS = 3
MAX_NOTICE_ANCHORS = 4
_MAX_TITLE_CHARS = 60

_DELETED = re.compile(r"\{--.*?--\}", re.DOTALL)
_INSERTED = re.compile(r"\{\+\+(.*?)\+\+\}", re.DOTALL)


@dataclass(frozen=True)
class RecordSummary:
    """Compact serving-time metadata for one cited source record."""

    cite: str
    kind: str
    text_bytes: int | None
    table_count: int
    section_titles: tuple[str, ...]
    section_count: int
    anchors: tuple[str, ...]
    extra_meta: str = ""
    client: str | None = None


def _clean_title(value: object) -> str:
    if value is None:
        return ""
    accepted = _INSERTED.sub(r"\1", _DELETED.sub("", str(value)))
    cleaned = " ".join(accepted.split())
    if len(cleaned) > _MAX_TITLE_CHARS:
        return cleaned[: _MAX_TITLE_CHARS - 3].rstrip() + "..."
    return cleaned


def extract_card_record_refs(frontmatter: dict[str, Any]) -> list[str]:
    """Record ids a card declares in `sources:` (bare strings or mappings with `ref`)."""
    if not isinstance(frontmatter, dict):
        return []
    sources = frontmatter.get("sources")
    if sources is None:
        return []
    items = sources if isinstance(sources, list) else [sources]
    refs: list[str] = []
    for item in items:
        raw = item.get("ref") if isinstance(item, dict) else item
        if isinstance(raw, str):
            stripped = raw.strip()
            if stripped and parse_id(stripped) is not None:
                refs.append(stripped)
    return list(dict.fromkeys(refs))


@lru_cache(maxsize=1024)
def _cached_doc_fallback(
    text_path: Path,
    text_mtime_ns: int,
    text_size: int,
    rows_path: Path | None,
    rows_mtime_ns: int,
    rows_size: int,
) -> tuple[int, tuple[str, ...]]:
    """Compute `(text_bytes, anchors)` on demand for older records without precomputed fields."""
    del text_mtime_ns, text_size, rows_mtime_ns, rows_size
    try:
        raw_text = text_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return 0, ()
    body = strip_frontmatter(raw_text)
    text_bytes = len(body.encode("utf-8"))
    rows: list[dict[str, Any]] = []
    if rows_path is not None:
        try:
            with rows_path.open(encoding="utf-8") as handle:
                for line in handle:
                    if line.strip():
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            rows.append(parsed)
        except (OSError, ValueError):
            rows = []
    anchors = tuple(extract_record_anchors(body, rows, max_anchors=MAX_NOTICE_ANCHORS))
    return text_bytes, anchors


def _doc_meta(version: Version) -> tuple[int, tuple[str, ...]]:
    """Read `(text_bytes, anchors)` from `record.yaml`, falling back to cached `text.md` parse."""
    header = version.header
    raw_bytes = header.get("text_bytes")
    has_bytes = isinstance(raw_bytes, int) and not isinstance(raw_bytes, bool) and raw_bytes >= 0
    raw_anchors = header.get("anchors")
    has_anchors = isinstance(raw_anchors, list) and all(
        isinstance(item, str) for item in raw_anchors
    )
    if has_bytes and has_anchors:
        anchors = tuple(a.strip() for a in raw_anchors if a.strip())[:MAX_NOTICE_ANCHORS]
        return int(raw_bytes), anchors

    text_path = version.location.path.with_name(TEXT)
    rows_path = version.location.path.with_name(ROWS)
    computed_bytes: int
    computed_anchors: tuple[str, ...]
    try:
        text_st = text_path.stat()
    except OSError:
        computed_bytes, computed_anchors = 0, ()
    else:
        try:
            rows_st = rows_path.stat()
            rows_arg: Path | None = rows_path
            rows_mtime, rows_size = rows_st.st_mtime_ns, rows_st.st_size
        except OSError:
            rows_arg, rows_mtime, rows_size = None, 0, 0
        computed_bytes, computed_anchors = _cached_doc_fallback(
            text_path, text_st.st_mtime_ns, text_st.st_size, rows_arg, rows_mtime, rows_size
        )

    final_bytes = int(raw_bytes) if has_bytes else computed_bytes
    final_anchors = (
        tuple(a.strip() for a in raw_anchors if a.strip())[:MAX_NOTICE_ANCHORS]
        if has_anchors
        else computed_anchors
    )
    return final_bytes, final_anchors


def _summarize_version(version: Version) -> RecordSummary:
    if version.kind == DOC:
        text_bytes, anchors = _doc_meta(version)
        tables = version.listed("tables")
        titles = [t for s in version.listed("sections") if (t := _clean_title(s.get("title")))]
        return RecordSummary(
            cite=version.cite,
            kind=version.kind,
            text_bytes=text_bytes,
            table_count=len(tables),
            section_titles=tuple(titles[:MAX_NOTICE_SECTIONS]),
            section_count=len(titles),
            anchors=anchors,
            client=version.client,
        )
    if version.kind == DIAGRAM:
        nodes = len(version.listed("nodes"))
        edges = len(version.listed("edges"))
        return RecordSummary(
            cite=version.cite,
            kind=version.kind,
            text_bytes=None,
            table_count=0,
            section_titles=(),
            section_count=0,
            anchors=(),
            extra_meta=f"{nodes} nodes, {edges} edges",
            client=version.client,
        )
    sheets = version.listed("sheets")
    names = [n for s in sheets if (n := _clean_title(s.get("name")))]
    row_total = sum(int(s.get("rows") or 0) for s in sheets)
    sheet_label = f"{len(sheets)} sheet" if len(sheets) == 1 else f"{len(sheets)} sheets"
    extra = f"{sheet_label}, {row_total} rows" if row_total else sheet_label
    return RecordSummary(
        cite=version.cite,
        kind=version.kind,
        text_bytes=None,
        table_count=0,
        section_titles=tuple(names[:MAX_NOTICE_SECTIONS]),
        section_count=len(names),
        anchors=(),
        extra_meta=extra,
        client=version.client,
    )


def available_card_records(
    records_dir: object,
    clients_dir: object,
    frontmatter: dict[str, Any],
    *,
    client: str | None = None,
) -> list[RecordSummary]:
    """Return available, in-scope source record summaries cited by a card.

    Strictly fail-closed: missing, malformed, or out-of-scope record ids are silently omitted.
    """
    has_records_dir = bool(records_dir and str(records_dir).strip())
    has_client_dir = bool(client is not None and clients_dir and str(clients_dir).strip())
    if not has_records_dir and not has_client_dir:
        return []
    refs = extract_card_record_refs(frontmatter)
    if not refs:
        return []
    try:
        roots = record_roots(records_dir, clients_dir, client)
    except (ValueError, OSError):
        return []
    if not roots:
        return []

    library = Library(roots)
    summaries: list[RecordSummary] = []
    seen_cites: set[str] = set()
    for ref in refs:
        parsed = parse_id(ref)
        if parsed is None or parsed.cite in seen_cites:
            continue
        try:
            version = library.find(parsed)
            summary = _summarize_version(version)
        except (Unresolved, RecordError, OSError):
            continue
        seen_cites.add(parsed.cite)
        summaries.append(summary)
    return summaries


def _format_record_line(
    summary: RecordSummary, *, include_sections: bool = True, include_anchors: bool = True
) -> str:
    meta_parts: list[str] = []
    if summary.text_bytes is not None:
        meta_parts.append(f"{summary.text_bytes / 1024:.1f} KB")
    if summary.table_count > 0:
        tbl_noun = "tbl" if summary.table_count == 1 else "tbls"
        meta_parts.append(f"{summary.table_count} {tbl_noun}")
    if summary.extra_meta:
        meta_parts.append(summary.extra_meta)
    name = f"{summary.cite} [client={summary.client}]" if summary.client else summary.cite
    base = f"- {name} ({', '.join(meta_parts)})" if meta_parts else f"- {name}"

    parts = [base]
    if include_sections and summary.section_titles:
        label = "sections" if summary.kind == DOC else "sheets"
        shown = "; ".join(summary.section_titles[:MAX_NOTICE_SECTIONS])
        more = summary.section_count - len(summary.section_titles[:MAX_NOTICE_SECTIONS])
        suffix = f" (+{more} more)" if more > 0 else ""
        parts.append(f"{label}: {shown}{suffix}")
    if include_anchors and summary.anchors:
        parts.append(f"anchors: {', '.join(summary.anchors[:MAX_NOTICE_ANCHORS])}")
    return " | ".join(parts)


def _scope_arguments(card_id: str) -> str:
    """The `find_records` arguments that scope a search to one card: a client card also needs its
    `client`, or the search is refused as out of scope and finds nothing."""
    client = client_of_id(card_id)
    return f'card_id="{card_id}"' + (f', client="{client}"' if client else "")


def _overflow_line(remaining: int, *, card_id: str | None = None) -> str:
    noun = "record" if remaining == 1 else "records"
    if card_id:
        return (
            f'- ... and {remaining} more cited {noun} '
            f'(call find_records(query, {_scope_arguments(card_id)}) or get_record to inspect)'
        )
    return f"- ... and {remaining} more cited {noun} (call find_records or get_record to inspect)"


def _fits(lines: Sequence[str], max_bytes: int) -> bool:
    return len("\n".join(lines).encode("utf-8")) <= max_bytes


def format_available_records_notice(
    summaries: Sequence[RecordSummary],
    *,
    max_bytes: int = DEFAULT_RECORD_NOTICE_MAX_BYTES,
    card_id: str | None = None,
) -> str:
    """Format the bounded plain-text source records notice appended to `get_card`."""
    if not summaries:
        return ""
    header = (
        "Available source records (call get_record or find_records with "
        + ("card_id and client" if client_of_id(card_id) else "card_id")
        + " to inspect):"
        if card_id
        else "Available source records (call get_record or find_records to inspect):"
    )
    if not _fits([header], max_bytes):
        header = "Available source records (call get_record or find_records to inspect):"
        if not _fits([header], max_bytes):
            return ""

    total = len(summaries)
    kept: list[str] = []
    for summary in summaries[:MAX_NOTICE_RECORDS]:
        remaining_after = total - (len(kept) + 1)
        tail = [_overflow_line(remaining_after, card_id=card_id)] if remaining_after > 0 else []
        full_line = _format_record_line(summary)
        if _fits([header, *kept, full_line, *tail], max_bytes):
            kept.append(full_line)
            continue
        # If even the first record's full line overflows a small budget, try compact forms.
        if not kept:
            compact_variants = (
                _format_record_line(summary, include_sections=True, include_anchors=False),
                _format_record_line(summary, include_sections=False, include_anchors=False),
            )
            chosen = next(
                (v for v in compact_variants if _fits([header, v, *tail], max_bytes)), None
            )
            if chosen is not None:
                kept.append(chosen)
                continue
        break

    remaining = total - len(kept)
    out = [header, *kept]
    if remaining > 0:
        overflow = _overflow_line(remaining, card_id=card_id)
        if not _fits([*out, overflow], max_bytes) and card_id:
            overflow = _overflow_line(remaining)
        if _fits([*out, overflow], max_bytes):
            out.append(overflow)
        elif not kept:
            return ""
    return "\n".join(out)
