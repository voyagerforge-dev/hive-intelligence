"""Bulk-table and near-duplicate table guards for extracted table records.

Detection streams `rows.jsonl` one row at a time so large tables are never held in memory, and
keeps a bounded bottom-k sketch of each table in a derived file beside the records, so a later
summary compares sketches and does not read the rows again. Both checks only report warnings:
they never block extraction or coverage and never drop a row or a record.
"""
from __future__ import annotations

import hashlib
import heapq
import json
import os
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from hiveingest.names import shown
from hiveingest.records import KINDS, ROWS, Records

# Table records with more than this many total rows are marked bulk in `record.yaml` counts.
# `hive-serve` uses the same value as its summary-only cap, `MAX_INDEXED_TABLE_ROWS`.
BULK_TABLE_ROWS = 10_000

# Near-duplicate table thresholds: equal sheet headers, row counts that differ by at most one row
# or 1 percent of the larger count (whichever is larger), and overlap of the bottom-k sketches of
# normalized row hashes at least 0.95. A group of more than `TABLE_DUP_MAX_GROUP` tables with equal
# headers is not compared pairwise and is reported as skipped.
TABLE_DUP_ROW_DELTA = 0.01
TABLE_DUP_JACCARD_MIN = 0.95
TABLE_DUP_SKETCH_SIZE = 1_000
TABLE_DUP_MAX_GROUP = 100
_SKIPPED_COLUMNS_SHOWN = 10

# Derived sketches live in the job directory beside the record kinds, never inside a record:
# `<job>/sketches/<kind directory>/<name>/<version>.json`.
_SKETCHES = "sketches"

# Spreadsheet record kinds the near-duplicate check compares, each only with its own kind.
_SHEET_KINDS = ("table", "mapping")

SheetHeaders = tuple[tuple[tuple[str, ...], ...], ...]


@dataclass(frozen=True)
class BulkTable:
    """One table record whose total row count exceeds `BULK_TABLE_ROWS`."""

    record: str
    source_file: str
    rows: int
    cells: int

    def to_dict(self) -> dict[str, object]:
        return {
            "record": self.record,
            "source_file": self.source_file,
            "rows": self.rows,
            "cells": self.cells,
        }


@dataclass(frozen=True)
class DuplicateTablePair:
    """Two table records, or two mapping records, flagged as near-duplicates."""

    kind: str
    left: str
    right: str
    overlap: float

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "left": self.left,
            "right": self.right,
            "overlap": round(self.overlap, 4),
        }


@dataclass(frozen=True)
class _TableMeta:
    kind: str
    record: str
    source_file: str
    rows: int
    cells: int
    headers: SheetHeaders
    version: Path
    extracted: str


def is_bulk_row_count(row_count: int) -> bool:
    """Whether a table record with `row_count` total rows exceeds `BULK_TABLE_ROWS`."""
    return row_count > BULK_TABLE_ROWS


def _source_file(header: Mapping[str, Any]) -> str:
    return shown(str(header["source"]["files"][0]))


def sheet_headers(header: Mapping[str, Any]) -> SheetHeaders:
    """Ordered column labels of each header row of each sheet, as `record.yaml` writes them."""
    per_sheet: list[tuple[tuple[str, ...], ...]] = []
    for sheet in header["sheets"]:
        rows: list[tuple[str, ...]] = []
        for entry in sheet["headers"]:
            columns = entry["columns"]
            ordered = sorted(columns, key=lambda letter: (len(letter), letter))
            labels = tuple(" ".join(str(columns[letter]).split()) for letter in ordered)
            if any(labels):
                rows.append(labels)
        per_sheet.append(tuple(rows))
    return tuple(per_sheet)


def row_counts_within_tolerance(left_rows: int, right_rows: int) -> bool:
    """Whether two positive row counts differ by at most `max(1, TABLE_DUP_ROW_DELTA * larger)`."""
    if left_rows <= 0 or right_rows <= 0:
        return False
    larger = max(left_rows, right_rows)
    allowed = max(Fraction(1), Fraction(str(TABLE_DUP_ROW_DELTA)) * larger)
    return abs(left_rows - right_rows) <= allowed


def normalized_row_hash(row: Mapping[str, Any]) -> int | None:
    """Deterministic integer hash of one row's normalized cell content, or None if skipped.

    Header rows and rows without non-empty cells return None. Record ids, sheet names, and
    row numbers are excluded so adding or removing a row does not shift any other row's hash.
    """
    if row.get("kind") == "header":
        return None
    fields = row.get("fields")
    if not isinstance(fields, Mapping):
        return None
    items: list[tuple[str, str]] = []
    for key, value in fields.items():
        norm_value = " ".join(str(value).split()).casefold()
        if norm_value:
            norm_key = " ".join(str(key).split()).casefold()
            items.append((norm_key, norm_value))
    if not items:
        return None
    items.sort()
    payload = json.dumps(items, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return int.from_bytes(hashlib.blake2b(payload, digest_size=16).digest(), "big")


def iter_table_rows(rows_path: Path) -> Iterator[dict[str, Any]]:
    """Stream table rows one JSONL line at a time without loading the file into memory."""
    with rows_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                yield parsed


def sketch_rows(rows: Iterable[Mapping[str, Any]]) -> tuple[int, ...]:
    """Stream `rows` and return the sorted `TABLE_DUP_SKETCH_SIZE` smallest distinct row hashes.

    A table with at most that many distinct rows keeps every row hash. Memory stays bounded by
    the sketch size, however large the table is.
    """
    largest_first: list[int] = []
    held: set[int] = set()
    for row in rows:
        digest = normalized_row_hash(row)
        if digest is None or digest in held:
            continue
        if len(largest_first) < TABLE_DUP_SKETCH_SIZE:
            heapq.heappush(largest_first, -digest)
            held.add(digest)
        elif digest < -largest_first[0]:
            held.discard(-heapq.heapreplace(largest_first, -digest))
            held.add(digest)
    return tuple(sorted(held))


def sketch_overlap(left: frozenset[int], right: frozenset[int]) -> float:
    """Share of the smallest hashes of the union of two sketches that both sketches hold.

    Returns 0.0 when both sketches are empty, so tables without data rows never false-match.
    """
    smallest = sorted(left | right)[:TABLE_DUP_SKETCH_SIZE]
    if not smallest:
        return 0.0
    shared = left & right
    return sum(digest in shared for digest in smallest) / len(smallest)


def _sketch_path(job_directory: Path, version: Path) -> Path:
    kind_directory = version.parent.parent.name
    return job_directory / _SKETCHES / kind_directory / version.parent.name / f"{version.name}.json"


def _fingerprint(extracted: str, rows_path: Path) -> list[int | str]:
    try:
        stat = rows_path.stat()
    except OSError:
        return [extracted]
    return [extracted, stat.st_size, stat.st_mtime_ns]


def _cached_sketch(path: Path, fingerprint: list[int | str]) -> tuple[int, ...] | None:
    try:
        stored = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(stored, dict) or stored.get("size") != TABLE_DUP_SKETCH_SIZE:
        return None
    if stored.get("rows") != fingerprint:
        return None
    hashes = stored.get("hashes")
    if not isinstance(hashes, list) or len(hashes) > TABLE_DUP_SKETCH_SIZE:
        return None
    if not all(isinstance(h, int) and not isinstance(h, bool) for h in hashes):
        return None
    if hashes != sorted(set(hashes)):
        return None
    return tuple(hashes)


def _store_sketch(path: Path, fingerprint: list[int | str], sketch: tuple[int, ...]) -> None:
    staging: str | None = None
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        handle, staging = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            json.dump(
                {"size": TABLE_DUP_SKETCH_SIZE, "rows": fingerprint, "hashes": list(sketch)}, out
            )
        os.replace(staging, path)
    except OSError:
        if staging is not None:
            Path(staging).unlink(missing_ok=True)


def table_sketch(job_directory: Path, version: Path, extracted: str) -> tuple[int, ...]:
    """The bottom-k sketch of one table record: the cached one, else built once from its rows.

    The cache is a derived file that records the `extracted` value of `record.yaml` and the size
    and modification time of `rows.jsonl`, so a sketch of rows that were since rewritten is never
    used. A cache that cannot be written is skipped: it never fails the summary.
    """
    path = _sketch_path(job_directory, version)
    rows_path = version / ROWS
    fingerprint = _fingerprint(extracted, rows_path)
    cached = _cached_sketch(path, fingerprint)
    if cached is not None:
        return cached
    sketch = sketch_rows(iter_table_rows(rows_path))
    _store_sketch(path, fingerprint, sketch)
    return sketch


def _load_table_metas(job_directory: Path) -> list[_TableMeta]:
    metas: list[_TableMeta] = []
    for kind in _SHEET_KINDS:
        records = Records(job_directory, KINDS[kind])
        for version in records.all():
            header = records.header(version)
            metas.append(
                _TableMeta(
                    kind=kind,
                    record=str(header["cite"]),
                    source_file=_source_file(header),
                    rows=header["counts"]["rows"],
                    cells=header["counts"]["cells"],
                    headers=sheet_headers(header),
                    version=version,
                    extracted=str(header["extracted"]),
                )
            )
    return metas


def _first_columns(meta: _TableMeta) -> list[str]:
    columns = next((row for sheet in meta.headers for row in sheet), ())
    return list(columns[:_SKIPPED_COLUMNS_SHOWN])


def _skipped_group(group: list[_TableMeta]) -> dict[str, object]:
    return {
        "kind": group[0].kind,
        "tables": len(group),
        "columns": _first_columns(group[0]),
        "reason": (
            f"more than {TABLE_DUP_MAX_GROUP} records share these headers, "
            "so they were not compared pairwise"
        ),
    }


def _unreadable(meta: _TableMeta, error: Exception) -> dict[str, object]:
    return {
        "kind": meta.kind,
        "tables": 1,
        "columns": _first_columns(meta),
        "record": meta.record,
        "reason": f"its rows could not be read ({type(error).__name__}), so it was not compared",
    }


def inspect_table_records(
    job_directory: Path,
) -> tuple[list[BulkTable], list[DuplicateTablePair], list[dict[str, object]]]:
    """Find bulk table records, near-duplicate record pairs (table with table, mapping with
    mapping), and records or header groups that could not be compared, in one job directory."""
    metas = _load_table_metas(job_directory)
    bulk = sorted(
        (
            BulkTable(meta.record, meta.source_file, meta.rows, meta.cells)
            for meta in metas
            if meta.kind == "table" and is_bulk_row_count(meta.rows)
        ),
        key=lambda item: (-item.rows, item.record),
    )

    by_headers: dict[tuple[str, SheetHeaders], list[_TableMeta]] = {}
    for meta in metas:
        if meta.rows > 0:
            by_headers.setdefault((meta.kind, meta.headers), []).append(meta)

    hashes: dict[str, frozenset[int] | None] = {}
    duplicates: list[DuplicateTablePair] = []
    skipped: list[dict[str, object]] = []

    def hashes_of(meta: _TableMeta) -> frozenset[int] | None:
        key = f"{meta.kind}:{meta.record}"
        if key not in hashes:
            try:
                hashes[key] = frozenset(table_sketch(job_directory, meta.version, meta.extracted))
            except (OSError, ValueError) as error:
                hashes[key] = None
                skipped.append(_unreadable(meta, error))
        return hashes[key]

    for group in by_headers.values():
        if len(group) > TABLE_DUP_MAX_GROUP:
            skipped.append(_skipped_group(group))
            continue
        ordered = sorted(group, key=lambda item: item.record)
        for i, left in enumerate(ordered):
            for right in ordered[i + 1 :]:
                if not row_counts_within_tolerance(left.rows, right.rows):
                    continue
                left_hashes, right_hashes = hashes_of(left), hashes_of(right)
                if left_hashes is None or right_hashes is None:
                    continue
                overlap = sketch_overlap(left_hashes, right_hashes)
                if overlap >= TABLE_DUP_JACCARD_MIN:
                    duplicates.append(
                        DuplicateTablePair(left.kind, left.record, right.record, overlap)
                    )

    duplicates.sort(key=lambda pair: (-pair.overlap, pair.left, pair.right))
    skipped.sort(
        key=lambda item: (-int(str(item["tables"])), str(item["kind"]), str(item["columns"]))
    )
    return bulk, duplicates, skipped


def table_guard_summary(job_directory: Path, *, limit: int = 10) -> dict[str, dict[str, object]]:
    """Bounded `bulk_tables`, `duplicate_tables` and `duplicate_scan_skipped` warning summaries."""
    bulk, duplicates, skipped = inspect_table_records(job_directory)
    return {
        "bulk_tables": {
            "threshold": BULK_TABLE_ROWS,
            "count": len(bulk),
            "listed": [item.to_dict() for item in bulk[:limit]],
            "not_listed": max(0, len(bulk) - limit),
        },
        "duplicate_tables": {
            "threshold": TABLE_DUP_JACCARD_MIN,
            "row_count_tolerance": TABLE_DUP_ROW_DELTA,
            "sketch_size": TABLE_DUP_SKETCH_SIZE,
            "count": len(duplicates),
            "pairs": [pair.to_dict() for pair in duplicates[:limit]],
            "not_listed": max(0, len(duplicates) - limit),
        },
        "duplicate_scan_skipped": {
            "max_group": TABLE_DUP_MAX_GROUP,
            "count": len(skipped),
            "listed": skipped[:limit],
            "not_listed": max(0, len(skipped) - limit),
        },
    }
