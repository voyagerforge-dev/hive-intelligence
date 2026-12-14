"""`find_records` and `get_record`: the corpus records, searched and read on demand.

Records hold source files whole: documents with their sections and table rows, mapping and table
records, and diagrams. They are the same family as the database objects: generated, kept out of
the concept index, and reached only through their own two tools. `hivegen.records` reads them from
disk, and decides which records a client context sees.

`find` searches a BM25F + exact-identifier index of the elements of the newest version of each
record (with full structured table `column: value` row indexing and optional `card_id` scoping).
`get` returns one element of one version by its id. No embeddings, no network, and no model call.

The manifest index is built in memory, once for each context, with filesystem stat checks
debounced by `DEFAULT_STAT_TTL_SECONDS` and immediate invalidation via `clear_cache()`.
"""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from array import array
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import yaml
from hivegen.exact_index import (
    extract_exact_identifiers,
    extract_table_row_identifiers,
)
from hivegen.records import (
    DIAGRAM,
    DOC,
    FRONT_MATTER,
    KINDS,
    Element,
    Library,
    RecordError,
    Root,
    Unresolved,
    Version,
    locations,
    newest,
    parse_id,
    record_roots,
)

from hiveserve import dbobjects
from hiveserve.ranking import STOPWORDS, tokenize
from hiveserve.resolver import (
    _is_record_text,
    card_path,
    client_of_id,
    clients_base,
    parse_frontmatter,
)

logger = logging.getLogger(__name__)

MAX_LIMIT = 100
DEFAULT_AUTO_INLINE_MAX_BYTES = 16 * 1024
DEFAULT_STAT_TTL_SECONDS = 5.0
RecordMode = Literal["auto", "outline", "full"]
TableFormat = Literal["markdown", "json"]
_VALID_MODES = ("auto", "outline", "full")
_VALID_TABLE_FORMATS = ("markdown", "json")
_PREVIEW = 300
_CELL = 200

# BM25F field weights for record element ranking: record/section titles weighted highest,
# structured table/sheet key-value rows boosted over raw prose, plus strong exact-ID boosts.
_BM25_K1 = 1.2
_W_TITLE = 3.0
_W_KV = 1.5
_W_BODY = 1.0
_B_TITLE = 0.5
_B_KV = 0.5
_B_BODY = 0.75
_W_EXACT = 8.0

_DELETED = re.compile(r"\{--.*?--\}", re.DOTALL)
_INSERTED = re.compile(r"\{\+\+(.*?)\+\+\}", re.DOTALL)
# A cell that is one technical name, such as `WID_GEAR` or `StoreGearBatch`.
_IDENTIFIER = re.compile(r"\w+_\w+|[a-z]+[A-Z]\w*|(?:[A-Z][a-z0-9]+){2,}")
# The lines of a section that are entries of their own: its tables and figures.
_APART = re.compile(r"\||Table t\d+ \{#|\[\[figure |Caption: |Text in the picture: |Diagram: ")
_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_RUN = re.compile(r"[^\W_]+")
_PART = r"[^/@#\s]+"
_VERSIONLESS_RECORD_ID = re.compile(
    rf"(?:{_PART}/)*(?:doc|mapping|table|diagram)/{_PART}"
)


def _accepted(text: object) -> str:
    """A text as it reads with every tracked change accepted: deleted text is not in it."""
    return _INSERTED.sub(r"\1", _DELETED.sub("", str(text)))


def _pending(value: object) -> bool:
    """Whether a value holds a tracked change that nobody accepted or rejected yet."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    return "{++" in text or "{--" in text


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}..."


# -- card citation selectors ------------------------------------------------------------------

def extract_card_record_selectors(
    frontmatter: Mapping[str, Any],
) -> tuple[list[tuple[str | None, str]], set[str]]:
    """Extract `(optional_cite, record_id)` pairs and the set of cited record ids from `sources:`.

    Accepts bare strings or mappings with `ref`, supporting both full versioned record ids
    (`<ns>/<kind>/<name>@<version>[#<anchor>]`) and versionless record ids
    (`<ns>/<kind>/<name>`). Non-record sources (URLs, plain filenames, SQL paths) are ignored.
    """
    if not isinstance(frontmatter, Mapping):
        return [], set()
    sources = frontmatter.get("sources")
    if sources is None:
        return [], set()
    items = sources if isinstance(sources, list) else [sources]
    selectors: list[tuple[str | None, str]] = []
    record_ids: set[str] = set()
    seen: set[tuple[str | None, str]] = set()
    for item in items:
        raw = item.get("ref") if isinstance(item, Mapping) else item
        if not isinstance(raw, str):
            continue
        stripped = raw.strip()
        if not stripped or "://" in stripped:
            continue
        parsed = parse_id(stripped)
        if parsed is not None:
            pair: tuple[str | None, str] = (parsed.cite, parsed.record)
            if pair not in seen:
                seen.add(pair)
                selectors.append(pair)
            record_ids.add(parsed.record)
            continue
        bare = stripped.split("#", 1)[0].strip()
        if _VERSIONLESS_RECORD_ID.fullmatch(bare):
            pair = (None, bare)
            if pair not in seen:
                seen.add(pair)
                selectors.append(pair)
            record_ids.add(bare)
    return selectors, record_ids


# -- BM25F + Exact-ID manifest index ----------------------------------------------------------

def _query_terms(query: str) -> list[str]:
    """Stemmed query terms with stopwords and spoken question words dropped."""
    return [dbobjects._stem(t) for t in dbobjects._terms(query)]


def _field_term_counts(text: str) -> Counter[str]:
    """Stemmed term frequencies for one indexed field, including camelCase/PascalCase parts."""
    counts: Counter[str] = Counter()
    if not text:
        return counts
    for token in tokenize(text):
        if token not in dbobjects._QUESTION_WORDS:
            counts[dbobjects._stem(token)] += 1
    for run in _RUN.findall(text):
        if run.islower() or run.isdigit():
            continue
        parts = [p.lower() for p in _CAMEL.findall(run)]
        if len(parts) > 1:
            for part in parts:
                if len(part) > 1 and part not in STOPWORDS and part not in dbobjects._QUESTION_WORDS:
                    counts[dbobjects._stem(part)] += 1
    return counts


class _RecordIndex:
    """In-memory BM25F + exact-identifier inverted index over record elements."""

    def __init__(self) -> None:
        self.rows: list[tuple] = []
        self.title_postings: dict[str, tuple[array, array]] = {}
        self.kv_postings: dict[str, tuple[array, array]] = {}
        self.body_postings: dict[str, tuple[array, array]] = {}
        self.exact_postings: dict[str, array] = {}
        self.title_len = array("I")
        self.kv_len = array("I")
        self.body_len = array("I")
        self.doc_freq: dict[str, int] = {}
        self._title_nonempty = 0
        self._kv_nonempty = 0
        self._body_nonempty = 0
        self._title_total = 0
        self._kv_total = 0
        self._body_total = 0

    def add_entry(
        self,
        row: tuple,
        *,
        title_text: str,
        kv_text: str,
        body_text: str,
        exact_ids: frozenset[str],
    ) -> None:
        number = len(self.rows)
        self.rows.append(row)

        t_counts = _field_term_counts(title_text)
        k_counts = _field_term_counts(kv_text)
        b_counts = _field_term_counts(body_text)

        t_len = sum(t_counts.values())
        k_len = sum(k_counts.values())
        b_len = sum(b_counts.values())
        self.title_len.append(t_len)
        self.kv_len.append(k_len)
        self.body_len.append(b_len)
        if t_len:
            self._title_nonempty += 1
            self._title_total += t_len
        if k_len:
            self._kv_nonempty += 1
            self._kv_total += k_len
        if b_len:
            self._body_nonempty += 1
            self._body_total += b_len

        for counts, postings in (
            (t_counts, self.title_postings),
            (k_counts, self.kv_postings),
            (b_counts, self.body_postings),
        ):
            for term, tf in counts.items():
                pair = postings.get(term)
                if pair is None:
                    postings[term] = pair = (array("I"), array("I"))
                pair[0].append(number)
                pair[1].append(tf)

        seen_terms = set(t_counts) | set(k_counts) | set(b_counts)
        for term in seen_terms:
            self.doc_freq[term] = self.doc_freq.get(term, 0) + 1

        for tok in exact_ids:
            posting = self.exact_postings.get(tok)
            if posting is None:
                self.exact_postings[tok] = posting = array("I")
            posting.append(number)

    def rank(self, query: str, keep: Callable[[tuple], bool], limit: int) -> list[tuple]:
        terms = sorted(set(_query_terms(query)))
        exact_query = extract_exact_identifiers(query)
        total = len(self.rows)
        if not total or (not terms and not exact_query):
            return []

        avg_title = (self._title_total / self._title_nonempty) if self._title_nonempty else 0.0
        avg_kv = (self._kv_total / self._kv_nonempty) if self._kv_nonempty else 0.0
        avg_body = (self._body_total / self._body_nonempty) if self._body_nonempty else 0.0

        scores: dict[int, float] = {}
        matched_terms: dict[int, int] = {}

        field_specs = (
            (self.title_postings, self.title_len, avg_title, _W_TITLE, _B_TITLE),
            (self.kv_postings, self.kv_len, avg_kv, _W_KV, _B_KV),
            (self.body_postings, self.body_len, avg_body, _W_BODY, _B_BODY),
        )

        for term in terms:
            df = self.doc_freq.get(term, 0)
            if df == 0:
                continue
            idf = math.log((1.0 + total) / (1.0 + df)) + 1.0
            term_docs: set[int] = set()
            for postings, lengths, avg_len, weight, b in field_specs:
                pair = postings.get(term)
                if pair is None or avg_len <= 0.0:
                    continue
                doc_ids, tfs = pair
                for idx in range(len(doc_ids)):
                    doc_id = doc_ids[idx]
                    tf = tfs[idx]
                    norm = 1.0 - b + b * (lengths[doc_id] / avg_len)
                    bm25 = (tf * (_BM25_K1 + 1.0)) / (tf + _BM25_K1 * norm)
                    scores[doc_id] = scores.get(doc_id, 0.0) + idf * weight * bm25
                    term_docs.add(doc_id)
            for doc_id in term_docs:
                matched_terms[doc_id] = matched_terms.get(doc_id, 0) + 1

        exact_hits: set[int] = set()
        for tok in exact_query:
            posting = self.exact_postings.get(tok)
            if not posting:
                continue
            exact_idf = math.log((1.0 + total) / (1.0 + len(posting))) + 1.0
            boost = _W_EXACT * exact_idf
            for doc_id in posting:
                scores[doc_id] = scores.get(doc_id, 0.0) + boost
                exact_hits.add(doc_id)

        denom = max(1, len(terms))
        ranked: list[tuple[float, str, int]] = []
        for doc_id, base_score in scores.items():
            row = self.rows[doc_id]
            if not keep(row):
                continue
            if terms:
                coverage = matched_terms.get(doc_id, 0) / denom
                if doc_id in exact_hits:
                    coverage = max(coverage, 1.0)
                final_score = base_score * (0.5 + 0.5 * coverage)
            else:
                final_score = base_score
            ranked.append((-final_score, row[0] or "", doc_id))

        ranked.sort()
        return [self.rows[doc_id] for _, _, doc_id in ranked[:limit]]


def _entry(
    version: Version,
    element: Element,
    section: str,
    title: str,
    preview: object,
    title_parts: list[str],
    kv_parts: list[str],
    body_parts: list[str],
    pending: bool,
) -> tuple[tuple, str, str, str, frozenset[str]]:
    cite = version.cite if element.anchor is None else f"{version.cite}#{element.anchor}"
    row = (cite, element.type, version.kind, version.record, version.version, version.client,
           section, title, preview, pending)
    record_name = version.record.replace("/", " ")
    title_text = " ".join(part for part in [record_name, section, *title_parts] if part)
    kv_text = " ".join(part for part in kv_parts if part)
    body_text = " ".join(part for part in body_parts if part)
    exact_ids = extract_exact_identifiers("\n".join(p for p in (title_text, kv_text, body_text) if p))
    return row, title_text, kv_text, body_text, exact_ids


def _cells(fields: dict) -> dict[str, str]:
    """The cells of a row that still hold text, as they read with every change accepted."""
    shown = {str(k): " ".join(_accepted(v).split()) for k, v in fields.items()}
    return {k: v for k, v in shown.items() if v}


def _row_entry(version: Version, element: Element, section: str, key: str, tags: list[str],
               extra: list[str]) -> tuple[tuple, str, str, str, frozenset[str]] | None:
    fields = element.data.get("fields") or {}
    cells = _cells(fields)
    if not cells:
        return None
    values = list(cells.values())
    leading = [key] if key else values[:2]
    # Keep wire-output title & preview bounded, while indexing every `column: value` pair whole.
    wire_title = _cut(" - ".join(leading), _CELL)
    wire_preview = {k: _cut(v, _CELL) for k, v in cells.items()}
    title_names = [
        *leading,
        *(v for v in values if _IDENTIFIER.fullmatch(v) and v not in leading),
    ]
    kv_pairs = [f"{k}: {v}" for k, v in cells.items()]
    return _entry(
        version,
        element,
        section,
        wire_title,
        wire_preview,
        title_names,
        [*tags, *kv_pairs],
        extra,
        _pending(fields),
    )


def _document_entries(version: Version) -> Iterator[tuple[tuple, str, str, str, frozenset[str]]]:
    for section in version.elements("section"):
        anchor = str(section.anchor)
        title = _accepted(section.data.get("title") or "") or "front matter"
        text = version.section_text(anchor, subsections=False)
        lines = text.split("\n")[0 if anchor == FRONT_MATTER else 1:]
        body = " ".join(_accepted("\n".join(
            line for line in lines if not _APART.match(line))).split())
        yield _entry(
            version, section, title, title, _cut(body, _PREVIEW),
            [title], [], [body], _pending(text),
        )
    for row in version.elements("row"):
        section = version.section_title(row.data.get("section"))
        found = _row_entry(version, row, section, "", [], [])
        if found:
            yield found
    for figure in version.elements("figure"):
        caption = _accepted(figure.data.get("caption") or "")
        labels = [_accepted(t) for t in figure.data.get("text") or ()]
        if not (caption or labels):
            continue
        section = version.section_title(figure.data.get("section"))
        yield _entry(
            version, figure, section, caption or "figure",
            _cut("; ".join(labels), _PREVIEW),
            [caption], ["figure", caption], labels, _pending(figure.data),
        )


def _sheet_entries(version: Version) -> Iterator[tuple[tuple, str, str, str, frozenset[str]]]:
    for row in version.elements("sheet row"):
        if row.data.get("kind") == "header":
            continue
        sheet = str(row.data.get("sheet", ""))
        group = _accepted(row.data.get("section") or "")
        comments = [_accepted(c.get("text", "")) for c in row.data.get("comments") or ()]
        found = _row_entry(version, row, sheet, _accepted(row.data.get("field") or ""), [group],
                           comments)
        if found:
            yield found


def _diagram_entries(version: Version) -> Iterator[tuple[tuple, str, str, str, frozenset[str]]]:
    found: list[tuple[Element, str, list[str]]] = []
    for kind in ("node", "edge", "label", "diagram row"):
        for element in version.elements(kind):
            data = element.data
            if (data.get("review") or {}).get("state") == "rejected":
                continue
            detail = [str(t) for t in data.get("detail") or ()]
            if kind == "edge":
                joined = f"{data['from_label']} -> {data['to_label']}"
                label = str(data.get("label", ""))
                title = f"{joined}: {label}" if label else joined
                found.append((element, title, [label, joined, *detail]))
            elif kind == "diagram row":
                cells = [str(c) for c in data.get("cells") or ()]
                found.append((element, " | ".join(cells), cells))
            else:
                title = str(data.get("label" if kind == "node" else "text", ""))
                found.append((element, title, [title, *detail]))
    name = version.location.name.replace("-", " ")
    everything = [text for _, _, texts in found for text in texts]
    yield _entry(
        version, version.element(None), "", name, _cut("; ".join(everything), _PREVIEW),
        [name], ["diagram"], everything, False,
    )
    for element, title, texts in found:
        if title.strip():
            yield _entry(
                version, element, "", _cut(title, _CELL),
                _cut("; ".join(texts[1:]), _PREVIEW),
                [title, texts[0]], ["diagram", *texts[:2]], texts, False,
            )


def _build(roots: list[Root]) -> _RecordIndex:
    versions: dict[tuple[str, str], list[Version]] = {}
    for root in roots:
        for location in locations(root):
            version = Version(location)
            versions.setdefault((version.kind, version.record), []).append(version)
    index = _RecordIndex()
    for _, held in sorted(versions.items()):
        for version in newest(held):
            entries = (_document_entries(version) if version.kind == DOC
                       else _diagram_entries(version) if version.kind == DIAGRAM
                       else _sheet_entries(version))
            for row, title_text, kv_text, body_text, exact_ids in entries:
                index.add_entry(
                    row,
                    title_text=title_text,
                    kv_text=kv_text,
                    body_text=body_text,
                    exact_ids=exact_ids,
                )
    return index


_cache_lock = threading.Lock()
# key -> (checked_monotonic_ts, signature, index)
_cache: dict[tuple, tuple[float, tuple, _RecordIndex]] = {}
# key -> (checked_monotonic_ts, signature, (by_cite, by_record))
_exact_id_cache: dict[
    tuple, tuple[float, tuple, tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]]]
] = {}


def _signature(roots: list[Root]) -> tuple:
    """What identifies the record files on disk: each file's path, mtime and size."""
    found = []
    for root in roots:
        for location in locations(root):
            for file in location.files():
                try:
                    stat = file.stat()
                except OSError:
                    continue
                found.append((str(file), stat.st_mtime_ns, stat.st_size))
    return tuple(found)


def _index_for(roots: list[Root]) -> _RecordIndex:
    """The manifest index of one context, rebuilt when a record file changes.

    Filesystem stat checks are debounced by `DEFAULT_STAT_TTL_SECONDS` so warm searches
    do not walk disk on every call; `clear_cache()` invalidates immediately.
    """
    key = tuple((str(root.path), root.client) for root in roots)
    now = time.monotonic()
    with _cache_lock:                       # single flight: one parse, however many callers
        hit = _cache.get(key)
        if hit is not None and (now - hit[0]) < DEFAULT_STAT_TTL_SECONDS:
            return hit[2]
        signature = _signature(roots)
        if hit is not None and hit[1] == signature:
            _cache[key] = (now, signature, hit[2])
            return hit[2]
        built = _build(roots)
        _cache[key] = (now, signature, built)
        return built


def _version_exact_ids(version: Version) -> frozenset[str]:
    """Extract all exact technical identifiers from one record version (body + full table rows)."""
    if version.kind == DOC:
        body_ids = extract_exact_identifiers(version.body_text, skip_figure_ocr=True)
        row_ids = extract_table_row_identifiers(version.rows)
        return body_ids | row_ids
    if version.kind == DIAGRAM:
        parts: list[str] = []
        for kind in ("node", "edge", "label", "diagram row"):
            for element in version.elements(kind):
                data = element.data
                if (data.get("review") or {}).get("state") == "rejected":
                    continue
                for field in ("label", "text", "from_label", "to_label"):
                    val = data.get(field)
                    if val:
                        parts.append(str(val))
                for seq_key in ("detail", "cells"):
                    for item in data.get(seq_key) or ():
                        parts.append(str(item))
        return extract_exact_identifiers("\n".join(parts))
    found = set(extract_table_row_identifiers(version.rows))
    for row in version.rows:
        field_name = row.get("field")
        if field_name:
            found.update(extract_exact_identifiers(str(field_name)))
        for comment in row.get("comments") or ():
            if isinstance(comment, Mapping) and comment.get("text"):
                found.update(extract_exact_identifiers(str(comment["text"])))
    return frozenset(found)


def _build_exact_id_maps(
    roots: list[Root],
) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]]:
    """Build `(by_cite, by_record)` exact-identifier maps over `roots`."""
    versions: dict[tuple[str, str], list[Version]] = {}
    for root in roots:
        for location in locations(root):
            try:
                version = Version(location)
                key = (version.kind, version.record)
            except (RecordError, OSError):
                logger.warning("skipping unreadable record at %s during exact-id propagation",
                               location.path)
                continue
            versions.setdefault(key, []).append(version)

    by_cite: dict[str, frozenset[str]] = {}
    by_record: dict[str, frozenset[str]] = {}
    for _, held in sorted(versions.items()):
        newest_cites = {v.cite for v in newest(held)}
        record_union: set[str] = set()
        record_name = held[0].record
        for version in held:
            try:
                ids = _version_exact_ids(version)
            except (RecordError, OSError):
                logger.warning("skipping unreadable record %s during exact-id propagation",
                               version.cite)
                continue
            if ids:
                by_cite[version.cite] = ids
                if version.cite in newest_cites:
                    record_union.update(ids)
        if record_union:
            by_record[record_name] = frozenset(record_union)
    return by_cite, by_record


def _exact_id_maps_for(
    roots: list[Root],
) -> tuple[dict[str, frozenset[str]], dict[str, frozenset[str]]]:
    if not roots:
        return {}, {}
    key = tuple((str(root.path), root.client) for root in roots)
    now = time.monotonic()
    with _cache_lock:
        hit = _exact_id_cache.get(key)
        if hit is not None and (now - hit[0]) < DEFAULT_STAT_TTL_SECONDS:
            return hit[2]
        signature = _signature(roots)
        if hit is not None and hit[1] == signature:
            _exact_id_cache[key] = (now, signature, hit[2])
            return hit[2]
        built = _build_exact_id_maps(roots)
        _exact_id_cache[key] = (now, signature, built)
        return built


def propagate_record_exact_ids(
    cards: list[dict],
    records_dir: object = None,
    clients_dir: object = None,
    *,
    client: str | None = None,
) -> list[dict]:
    """Attach `_propagated_exact_ids` from cited source records onto scoped candidate cards.

    Strictly enforces client isolation via `client_of_id`:
    - Shared cards (`client_of_id(id) is None`) ONLY receive exact identifiers from shared
      records under `records_dir`, NEVER from any client record under `clients_dir`.
    - Client cards (`client_of_id(id) == client`) receive exact identifiers from shared
      records plus that exact client's records under `clients_dir/<client>/`.
    """
    has_records = bool(records_dir and str(records_dir).strip())
    has_client = bool(client is not None and clients_dir and str(clients_dir).strip())
    if not cards or (not has_records and not has_client):
        return cards

    shared_roots = record_roots(records_dir, "", client=None) if has_records else []
    client_only_roots = (
        [r for r in record_roots("", clients_dir, client=client) if r.client == client]
        if has_client
        else []
    )
    if not shared_roots and not client_only_roots:
        return cards

    shared_by_cite, shared_by_record = _exact_id_maps_for(shared_roots)
    client_by_cite, client_by_record = _exact_id_maps_for(client_only_roots)
    if not shared_by_cite and not shared_by_record and not client_by_cite and not client_by_record:
        return cards

    enriched: list[dict] = []
    for card in cards:
        selectors, _ = extract_card_record_selectors(card)
        if not selectors:
            enriched.append(card)
            continue
        card_client = client_of_id(str(card.get("id") or ""))
        if card_client is not None and card_client != client:
            enriched.append(card)
            continue
        propagated: set[str] = set()
        for cite, rec in selectors:
            if cite is not None:
                if cite in shared_by_cite:
                    propagated.update(shared_by_cite[cite])
                if card_client is not None and cite in client_by_cite:
                    propagated.update(client_by_cite[cite])
            else:
                if rec in shared_by_record:
                    propagated.update(shared_by_record[rec])
                if card_client is not None and rec in client_by_record:
                    propagated.update(client_by_record[rec])
        if propagated:
            updated = dict(card)
            updated["_propagated_exact_ids"] = frozenset(propagated)
            enriched.append(updated)
        else:
            enriched.append(card)
    return enriched


def clear_cache() -> None:
    """Forget every built manifest and record exact-ID map. For tests and deliberate reload."""
    with _cache_lock:
        _cache.clear()
        _exact_id_cache.clear()


def _resolve_card_scope(
    concepts_dir: object,
    clients_dir: object,
    card_id: str,
    client: str | None,
) -> tuple[str | None, set[str]] | None:
    """Resolve `card_id` to `(card_client, cited_record_ids)` under strict client isolation.

    Returns `None` (fail-closed) when `card_id` is out of `client`'s scope, missing,
    traverses outside its root, or cites no source records.
    """
    cleaned = card_id.strip()
    if not cleaned:
        return None
    card_client = client_of_id(cleaned)
    if card_client is not None and card_client != client:
        return None
    if ".." in cleaned.split("/"):
        return None

    path: Path | None
    if card_client is not None:
        cdir = clients_base(clients_dir)
        if cdir is None:
            return None
        base = cdir.resolve()
        candidate = (base / f"{cleaned[len('clients/'):]}.md").resolve()
        path = (
            candidate
            if (base == candidate or base in candidate.parents)
            and candidate.exists()
            and not _is_record_text(candidate)
            else None
        )
    else:
        if concepts_dir is None or not str(concepts_dir).strip():
            raise ValueError("CONCEPTS_DIR must name an existing directory when card_id is set")
        cpath = Path(str(concepts_dir).strip()).expanduser()
        if not cpath.is_dir():
            raise ValueError("CONCEPTS_DIR must name an existing directory when card_id is set")
        path = card_path(cpath, cleaned, clients_dir=None)

    if path is None:
        return None
    try:
        frontmatter = parse_frontmatter(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    _, cited_records = extract_card_record_selectors(frontmatter)
    if not cited_records:
        return None
    return card_client, cited_records


def find(records_dir, clients_dir, query: str, client: str | None = None,
         kind: str | None = None, record: str | None = None, limit: int = 20,
         card_id: str | None = None, concepts_dir=None) -> list[dict]:
    """The elements that answer `query`, best first, among the records that `client` sees.

    When `card_id` is provided, restricts search to source records cited in that card's
    `sources:` frontmatter, strictly enforcing client isolation (fail-closed if `card_id`
    belongs to another client, is missing, or cites no resolvable records).
    """
    if kind is not None and kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_LIMIT}")

    card_scope: tuple[str | None, set[str]] | None = None
    if card_id is not None:
        card_scope = _resolve_card_scope(concepts_dir, clients_dir, card_id, client)
        if card_scope is None:
            return []

    roots = record_roots(records_dir, clients_dir, client)
    if not roots or (not _query_terms(query) and not extract_exact_identifiers(query)):
        return []

    def keep(row: tuple) -> bool:
        if kind is not None and row[2] != kind:
            return False
        if record is not None and row[3] != record:
            return False
        if card_scope is not None:
            scoped_client, cited_records = card_scope
            if row[3] not in cited_records:
                return False
            # Shared cards may never match client records, even when `client` is passed.
            if scoped_client is None and row[5] is not None:
                return False
        return True

    hits = []
    for row in _index_for(roots).rank(query, keep, limit):
        cite, element, _, held, version, owner, section, title, preview, pending = row
        hit = {"id": cite, "type": element, "record": held, "version": version, "client": owner,
               "section": section or None, "title": title, "preview": preview}
        if pending:
            hit["pending_change"] = True
        hits.append({key: value for key, value in hit.items() if value is not None})
    return hits


# -- one element ------------------------------------------------------------------------------

def _paged(items: list, offset: int, max_chars: int) -> dict:
    """The items from `offset` that fit in one answer, at least one, and where the next starts."""
    page: list = []
    used = 0
    for item in items[offset:]:
        used += len(json.dumps(item, ensure_ascii=False, default=str))
        if page and used > max_chars:
            break
        page.append(item)
    reached = offset + len(page)
    found: dict = {"row_count": len(items), "rows": page}
    if reached < len(items):
        found["next_offset"] = reached
    return found


def _paged_lists(lists: dict[str, list], offset: int, max_chars: int) -> dict:
    """One page of several lists that are read one after another, with one offset for all."""
    page = _paged([(key, item) for key, items in lists.items() for item in items],
                  offset, max_chars)
    found: dict = {key: [item for held, item in page["rows"] if held == key] for key in lists}
    if "next_offset" in page:
        found["next_offset"] = page["next_offset"]
    return found


def _section(version: Version, element: Element, offset: int, max_chars: int) -> dict:
    anchor = str(element.anchor)
    data = element.data
    text = version.section_text(anchor)
    below = [{"id": f"{version.cite}#{s['id']}", "title": s.get("title")}
             for s in version.subsections(anchor)]
    if len(text) > max_chars:
        # The section alone. Each subsection is listed, to be read by its own id.
        text = version.section_text(anchor, subsections=False)
    found: dict = {"title": data.get("title"), "number": data.get("number"),
                   "level": data.get("level"), "parent": data.get("parent"),
                   "text": text[offset: offset + max_chars], "pending_change": _pending(text)}
    if below:
        found["subsections"] = below
    if offset + max_chars < len(text):
        found["next_offset"] = offset + max_chars
    return found


def _table_columns(declared: object, rows: Sequence[dict[str, Any]]) -> list[str]:
    cols: list[str] = []
    seen: set[str] = set()
    for row in rows:
        fields = row.get("fields")
        if isinstance(fields, dict):
            for key in fields:
                name = str(key)
                if name not in seen:
                    seen.add(name)
                    cols.append(name)
    if cols:
        return cols
    if isinstance(declared, list):
        return [str(c) for c in declared]
    return []


def _collapse_cell(value: object) -> str:
    return " ".join(str("" if value is None else value).split())


def _md_cell(value: object) -> str:
    return _collapse_cell(value).replace("|", "\\|")


def _row_label(row: dict[str, Any]) -> str:
    return str(row.get("id", "")).rpartition("#")[2]


def _render_table_markdown(
    declared_columns: object,
    rows: Sequence[dict[str, Any]],
    offset: int,
    max_chars: int | None,
) -> tuple[str, list[dict[str, Any]], int | None]:
    """Render rows of a table as a Markdown pipe table (any count of columns but two, with the
    row id first) or `[row id] key: value` bullets (two columns)."""
    cols = _table_columns(declared_columns, rows)
    if not rows or offset >= len(rows):
        if len(cols) == 2 or not cols:
            return "", [], None
        header = "| row | " + " | ".join(_md_cell(c) for c in cols) + " |"
        sep = "|" + "|".join("---" for _ in range(len(cols) + 1)) + "|"
        return f"{header}\n{sep}", [], None

    page_rows: list[dict[str, Any]] = []
    if len(cols) == 2:
        k_col, v_col = cols[0], cols[1]
        lines: list[str] = []
        used = 0
        for row in rows[offset:]:
            fields = row.get("fields") or {}
            key = _collapse_cell(fields.get(k_col, ""))
            val = _collapse_cell(fields.get(v_col, ""))
            if key and val:
                line = f"- [{_row_label(row)}] {key}: {val}"
            elif key:
                line = f"- [{_row_label(row)}] {key}"
            else:
                line = f"- [{_row_label(row)}] {val}"
            added = len(line) + (1 if lines else 0)
            if page_rows and max_chars is not None and used + added > max_chars:
                break
            lines.append(line)
            page_rows.append(row)
            used += added
        reached = offset + len(page_rows)
        next_offset = reached if reached < len(rows) else None
        return "\n".join(lines), page_rows, next_offset

    header = "| row | " + " | ".join(_md_cell(c) for c in cols) + " |"
    sep = "|" + "|".join("---" for _ in range(len(cols) + 1)) + "|"
    lines = [header, sep]
    used = len(header) + 1 + len(sep)
    for row in rows[offset:]:
        fields = row.get("fields") or {}
        cells = [_md_cell(_row_label(row)), *(_md_cell(fields.get(c, "")) for c in cols)]
        line = "| " + " | ".join(cells) + " |"
        added = 1 + len(line)
        if page_rows and max_chars is not None and used + added > max_chars:
            break
        lines.append(line)
        page_rows.append(row)
        used += added
    reached = offset + len(page_rows)
    next_offset = reached if reached < len(rows) else None
    return "\n".join(lines), page_rows, next_offset


def _whole(
    version: Version,
    offset: int,
    max_chars: int,
    *,
    mode: RecordMode = "auto",
) -> dict:
    """The outline or full text of a document, outline of a spreadsheet, or diagram whole."""
    header = version.header

    def listed(key: str, *fields: str) -> list[dict]:
        return [{"id": item.get("cite") or f"{version.cite}#{item['id']}",
                 **{f: item.get(f) for f in fields}} for item in version.listed(key)]

    if version.kind == DOC:
        body = version.body_text
        text_bytes = len(body.encode("utf-8"))
        if mode == "full":
            found: dict[str, Any] = {
                "text": body[offset: offset + max_chars],
                "text_bytes": text_bytes,
                "pending_change": _pending(body),
            }
            if offset + max_chars < len(body):
                found["next_offset"] = offset + max_chars
            return found

        outline = _paged_lists(
            {"sections": listed("sections", "number", "title", "level"),
             "tables": listed("tables", "section", "rows", "columns", "caption"),
             "figures": listed("figures", "section", "state", "caption")},
            offset, max_chars,
        )
        if mode == "outline":
            return {**outline, "text_bytes": text_bytes}

        # mode == "auto": inline full clean body when within the byte threshold and page budget.
        if offset == 0 and text_bytes <= DEFAULT_AUTO_INLINE_MAX_BYTES and len(body) <= max_chars:
            return {
                **outline,
                "text": body,
                "text_bytes": text_bytes,
                "inline_full": True,
                "pending_change": _pending(body),
            }
        return {
            **outline,
            "text_bytes": text_bytes,
            "inline_full": False,
            "hint": (
                f"Document body is {text_bytes} bytes (auto-inline threshold is "
                f"{DEFAULT_AUTO_INLINE_MAX_BYTES} bytes). Pass mode='full' to read paged full text "
                f"(up to {max_chars} chars per page) or sections=[...] to fetch specific "
                f"sections/tables in one call."
            ),
        }
    if version.kind == DIAGRAM:
        paged = _paged_lists(
            {"nodes": version.listed("nodes"),
             "edges": [e.data for e in version.elements("edge")],
             "labels": version.listed("labels"), "table_rows": version.listed("rows"),
             "mermaid": str(header.get("mermaid") or "").splitlines(keepends=True)},
            offset, max_chars)
        return {"derivation": header.get("derivation"), "review": header.get("review"),
                **paged, "mermaid": "".join(paged["mermaid"])}
    return {"counts": header.get("counts"),
            **_paged_lists({"sheets": listed("sheets", "name", "state", "rows", "headers"),
                            "notes": version.listed("notes")}, offset, max_chars)}


def _table_content(
    version: Version,
    element: Element,
    offset: int,
    max_chars: int,
    *,
    table_format: TableFormat = "markdown",
) -> dict:
    data = element.data
    rows = [{"id": r["id"], "fields": r.get("fields")}
            for r in version.rows_of_table(str(data["id"]))]
    if table_format == "json":
        return {"columns": data.get("columns"), "caption": data.get("caption"),
                "table_format": "json",
                **_paged(rows, offset, max_chars), "pending_change": _pending(rows)}
    rendered, page_rows, next_offset = _render_table_markdown(
        data.get("columns"), rows, offset, max_chars
    )
    found: dict[str, Any] = {
        "columns": data.get("columns"),
        "caption": data.get("caption"),
        "table_format": "markdown",
        "row_count": len(rows),
        "text": rendered,
        "pending_change": _pending(page_rows),
    }
    if next_offset is not None:
        found["next_offset"] = next_offset
    return found


def _section_without_requested(version: Version, anchor: str, requested: set[str]) -> str:
    """A section with every section under it, except those requested on their own and what is
    under them: those get their own block."""
    left_out: set[str] = set()
    ids = [anchor]
    for below in version.subsections(anchor):
        below_id = str(below["id"])
        if below_id in requested or below.get("parent") in left_out:
            left_out.add(below_id)
        else:
            ids.append(below_id)
    parts = (version.section_text(a, subsections=False) for a in ids)
    return "\n\n".join(part for part in parts if part)


def _format_multi_element(
    version: Version,
    anchor: str,
    element: Element,
    *,
    requested_set: set[str],
    table_format: TableFormat,
) -> str:
    data = element.data
    if element.type == "section":
        title = str(data.get("title") or "").strip()
        label = f" ({title})" if title else ""
        body = _section_without_requested(version, anchor, requested_set)
        return f"=== {version.cite}#{anchor}{label} ===\n{body}"
    caption = str(data.get("caption") or "").strip()
    label = f"Table: {caption}" if caption else "Table"
    rows = [{"id": r["id"], "fields": r.get("fields")}
            for r in version.rows_of_table(str(data["id"]))]
    if table_format == "markdown":
        rendered, _, _ = _render_table_markdown(data.get("columns"), rows, 0, None)
        columns = _table_columns(data.get("columns"), rows)
        if len(columns) == 2:
            rendered = f"Columns: {', '.join(columns)}\n{rendered}"
    else:
        rendered = json.dumps(rows, ensure_ascii=False)
    return f"=== {version.cite}#{anchor} ({label}) ===\n{rendered}"


def _multi_sections(
    version: Version,
    sections: Sequence[str],
    max_chars: int,
    *,
    table_format: TableFormat,
) -> dict[str, Any]:
    wanted_anchors = list(dict.fromkeys(item.strip() for item in sections))

    resolved: list[tuple[str, Element]] = []
    unknown: list[str] = []
    unsupported: list[str] = []
    for anchor in wanted_anchors:
        try:
            element = version.element(anchor)
        except Unresolved:
            unknown.append(anchor)
            continue
        if element.type in ("section", "table"):
            resolved.append((anchor, element))
        else:
            unsupported.append(anchor)

    if not resolved:
        reasons = []
        if unknown:
            reasons.append(f"unknown section/table id(s) in {version.cite}: {', '.join(unknown)}")
        if unsupported:
            reasons.append(f"not a section or table: {', '.join(unsupported)}")
        found: dict[str, Any] = {"found": False, "reason": "; ".join(reasons)}
        if unknown:
            found["unknown_sections"] = unknown
        if unsupported:
            found["unsupported_sections"] = unsupported
        return found

    requested_set = {anchor for anchor, _ in resolved}
    parts: list[str] = []
    returned: list[str] = []
    truncated: list[str] = []
    has_table = False
    used = 0

    for idx, (anchor, element) in enumerate(resolved):
        if element.type == "table":
            has_table = True
        block = _format_multi_element(
            version, anchor, element, requested_set=requested_set, table_format=table_format
        )
        sep = 2 if parts else 0
        if used + sep + len(block) <= max_chars:
            parts.append(block)
            returned.append(anchor)
            used += sep + len(block)
        elif not parts and max_chars > 0:
            parts.append(block[:max_chars])
            returned.append(anchor)
            truncated.extend(a for a, _ in resolved[idx:])
            break
        else:
            truncated.extend(a for a, _ in resolved[idx:])
            break

    text = "\n\n".join(parts)
    result: dict[str, Any] = {
        "text": text,
        "sections_returned": returned,
        "pending_change": _pending(text),
    }
    if has_table:
        result["table_format"] = table_format
    if truncated:
        result["truncated_sections"] = truncated
    if unknown:
        result["unknown_sections"] = unknown
    if unsupported:
        result["unsupported_sections"] = unsupported
    return result


def _content(
    version: Version,
    element: Element,
    offset: int,
    max_chars: int,
    *,
    mode: RecordMode = "auto",
    table_format: TableFormat = "markdown",
) -> dict:
    data = element.data
    match element.type:
        case "record":
            return _whole(
                version,
                offset,
                max_chars,
                mode=mode,
            )
        case "section":
            return _section(version, element, offset, max_chars)
        case "table":
            return _table_content(version, element, offset, max_chars, table_format=table_format)
        case "sheet":
            rows = [{k: v for k, v in r.items() if k != "sheet"}
                    for r in version.rows_of_sheet(str(element.anchor))]
            return {"name": data.get("name"), "state": data.get("state"),
                    "headers": data.get("headers"), **_paged(rows, offset, max_chars)}
        case "column row":
            return {"columns": data.get("columns")}
        case "row":
            return {"table": data.get("table"), "row": data.get("row"),
                    "fields": data.get("fields"),
                    "pending_change": _pending(data.get("fields"))}
        case _:
            held = {k: v for k, v in data.items() if k not in ("id", "cite", "section")}
            if element.type == "sheet row" and data.get("section"):
                held["group"] = data["section"]
            return {**held, "pending_change": _pending(held)}


def get(
    records_dir,
    clients_dir,
    record_id: str,
    client: str | None = None,
    offset: int = 0,
    max_chars: int = 40_000,
    *,
    mode: RecordMode = "auto",
    sections: list[str] | None = None,
    table_format: TableFormat = "markdown",
) -> dict:
    """One element, multiple elements, or one version of a record, by id, as `client` sees it.

    An id that resolves to nothing is an answer, `found: false` with the reason, and not an
    error. A client record that the context does not see is answered as one that is not there.
    """
    if offset < 0:
        raise ValueError("offset must not be negative")
    if mode not in _VALID_MODES:
        raise ValueError(f"mode must be one of {', '.join(_VALID_MODES)}")
    if table_format not in _VALID_TABLE_FORMATS:
        raise ValueError(f"table_format must be one of {', '.join(_VALID_TABLE_FORMATS)}")
    if sections is not None and (
        not isinstance(sections, list)
        or not sections
        or not all(isinstance(item, str) and item.strip() for item in sections)
    ):
        raise ValueError("sections must be a non-empty list of section or table ids")
    wanted = parse_id(record_id.strip())
    if wanted is None:
        return {"id": record_id, "found": False,
                "reason": "not a record id: use <namespace>/<doc|mapping|table|diagram>/<name>"
                          "@<version>, with #<element> for one element"}
    if sections is not None and wanted.anchor is not None:
        raise ValueError(
            "sections cannot be combined with a #element anchor in record_id; "
            "pass the whole record id without #element"
        )
    library = Library(record_roots(records_dir, clients_dir, client))
    try:
        version, element = library.resolve(wanted)
    except Unresolved as error:
        return {"id": record_id, "found": False, "reason": str(error)}
    versions = library.versions(wanted)
    found: dict[str, Any] = {
        "id": str(wanted), "found": True, "type": element.type, "record": version.record,
        "version": version.version, "versions": [v.version for v in versions],
        "newest_versions": [v.version for v in newest(versions)],
        "source_files": (version.header.get("source") or {}).get("files"),
    }
    if version.client is not None:
        found["client"] = version.client
    if sections is not None:
        if version.kind != DOC:
            return {
                "id": str(wanted),
                "found": False,
                "reason": f"sections is only supported for document records, not {version.kind}",
            }
        multi = _multi_sections(version, sections, max_chars, table_format=table_format)
        if multi.get("found") is False:
            return {"id": str(wanted), **multi}
        found["type"] = "sections"
        return {**found, **{k: v for k, v in multi.items() if v is not None}}
    section = element.data.get("section") if version.kind == DOC else None
    if section:
        found["section"] = {"id": section, "title": version.section_title(section)}
    content = _content(
        version,
        element,
        offset,
        max_chars,
        mode=mode,
        table_format=table_format,
    )
    return {**found, **{k: v for k, v in content.items() if v is not None}}
