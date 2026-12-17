"""Bulk-table and near-duplicate table guards for extracted table records.

Detection streams `rows.jsonl` one row at a time so large tables are never held in memory.
Both checks only report warnings: they never block extraction or coverage and never drop a row
or a record.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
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

# Near-duplicate table thresholds: equal sheet headers, row counts within 1 percent, and
# Jaccard overlap of sampled normalized row hashes (divisible by 100) at least 0.95.
TABLE_DUP_ROW_DELTA = 0.01
TABLE_DUP_JACCARD_MIN = 0.95
TABLE_DUP_SAMPLE_MODULUS = 100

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
    """Two table records flagged as near-duplicates."""

    left: str
    right: str
    overlap: float

    def to_dict(self) -> dict[str, object]:
        return {
            "left": self.left,
            "right": self.right,
            "overlap": round(self.overlap, 4),
        }


@dataclass(frozen=True)
class _TableMeta:
    record: str
    source_file: str
    rows: int
    cells: int
    bulk: bool
    headers: SheetHeaders
    rows_path: Path


def is_bulk_row_count(row_count: int) -> bool:
    """Whether a table record with `row_count` total rows exceeds `BULK_TABLE_ROWS`."""
    return row_count > BULK_TABLE_ROWS


def _non_bool_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _table_row_count(header: Mapping[str, Any]) -> int:
    """Total row count declared in `record.yaml`, without reading `rows.jsonl`."""
    counts = header.get("counts")
    header_rows = _non_bool_int(counts.get("rows")) if isinstance(counts, Mapping) else None
    sheet_total = 0
    sheets = header.get("sheets")
    if isinstance(sheets, list):
        for sheet in sheets:
            if isinstance(sheet, Mapping):
                raw = _non_bool_int(sheet.get("rows"))
                if raw is not None and raw > 0:
                    sheet_total += raw
    if header_rows is not None and header_rows >= 0:
        return max(header_rows, sheet_total)
    return sheet_total


def _table_cell_count(header: Mapping[str, Any]) -> int:
    """Total cell count declared in `record.yaml`, without reading `rows.jsonl`."""
    counts = header.get("counts")
    header_cells = _non_bool_int(counts.get("cells")) if isinstance(counts, Mapping) else None
    sheet_total = 0
    sheets = header.get("sheets")
    if isinstance(sheets, list):
        for sheet in sheets:
            if isinstance(sheet, Mapping):
                raw = _non_bool_int(sheet.get("cells"))
                if raw is not None and raw > 0:
                    sheet_total += raw
    if header_cells is not None and header_cells >= 0:
        return max(header_cells, sheet_total)
    return sheet_total


def _source_file(header: Mapping[str, Any]) -> str:
    source = header.get("source")
    if isinstance(source, Mapping):
        files = source.get("files")
        if isinstance(files, list) and files:
            return shown(str(files[0]))
    return ""


def _column_order(key: str) -> tuple[int, int, str]:
    upper = key.strip().upper()
    if upper.isalpha() and len(upper) <= 3:
        return (0, len(upper), upper)
    return (1, len(key), key)


def _header_columns(entry: object) -> tuple[str, ...]:
    if not isinstance(entry, Mapping):
        return ()
    cols = entry.get("columns")
    if isinstance(cols, Mapping):
        ordered = sorted(cols.items(), key=lambda pair: _column_order(str(pair[0])))
        labels = tuple(" ".join(str(v).split()) for _, v in ordered)
        return labels if any(labels) else ()
    if isinstance(cols, list):
        labels = tuple(" ".join(str(v).split()) for v in cols)
        return labels if any(labels) else ()
    return ()


def sheet_headers(header: Mapping[str, Any]) -> SheetHeaders:
    """Ordered column headers of each sheet from `record.yaml`."""
    sheets = header.get("sheets")
    if not isinstance(sheets, list):
        return ()
    per_sheet: list[tuple[tuple[str, ...], ...]] = []
    for sheet in sheets:
        if not isinstance(sheet, Mapping):
            continue
        raw_headers = sheet.get("headers")
        if not isinstance(raw_headers, list) or not raw_headers:
            per_sheet.append(())
            continue
        if all(isinstance(item, str) for item in raw_headers):
            labels = tuple(" ".join(item.split()) for item in raw_headers)
            per_sheet.append((labels,) if any(labels) else ())
        else:
            extracted = tuple(cols for item in raw_headers if (cols := _header_columns(item)))
            per_sheet.append(extracted)
    return tuple(per_sheet)


def row_counts_within_tolerance(
    left_rows: int,
    right_rows: int,
    *,
    tolerance: float = TABLE_DUP_ROW_DELTA,
) -> bool:
    """Whether two positive row counts differ by at most `tolerance` (default 1 percent)."""
    if left_rows <= 0 or right_rows <= 0:
        return False
    larger = max(left_rows, right_rows)
    return Fraction(abs(left_rows - right_rows), larger) <= Fraction(str(tolerance))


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
    if not rows_path.is_file():
        return
    with rows_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            parsed = json.loads(stripped)
            if isinstance(parsed, dict):
                yield parsed


def sample_row_hashes(
    rows: Iterable[Mapping[str, Any]],
    *,
    modulus: int = TABLE_DUP_SAMPLE_MODULUS,
) -> tuple[Counter[int], int]:
    """Stream `rows` and return `(sampled_hashes, data_rows)`.

    Retains only rows whose normalized hash is divisible by `modulus`, bounding memory to roughly
    `1 / modulus` of distinct rows.
    """
    if modulus < 1:
        raise ValueError(f"sample modulus must be at least 1, got {modulus}")
    sampled: Counter[int] = Counter()
    data_rows = 0
    for row in rows:
        digest = normalized_row_hash(row)
        if digest is None:
            continue
        data_rows += 1
        if digest % modulus == 0:
            sampled[digest] += 1
    return sampled, data_rows


def sample_jaccard(left: Counter[int], right: Counter[int]) -> float:
    """Multiset Jaccard overlap `|A ∩ B| / |A ∪ B|` of two sampled row-hash counters.

    Returns 0.0 when either sample is empty so tables without sampled rows never false-match.
    """
    if not left or not right:
        return 0.0
    if len(left) > len(right):
        left, right = right, left
    inter = sum(min(count, right[digest]) for digest, count in left.items() if digest in right)
    union = left.total() + right.total() - inter
    return inter / union if union else 0.0


def _load_table_metas(job_directory: Path) -> list[_TableMeta]:
    records = Records(job_directory, KINDS["table"])
    metas: list[_TableMeta] = []
    for version in records.all():
        header = records.header(version)
        cite = str(header["cite"])
        row_count = _table_row_count(header)
        cell_count = _table_cell_count(header)
        counts = header.get("counts")
        marked = isinstance(counts, Mapping) and bool(counts.get("bulk"))
        metas.append(
            _TableMeta(
                record=cite,
                source_file=_source_file(header),
                rows=row_count,
                cells=cell_count,
                bulk=marked or is_bulk_row_count(row_count),
                headers=sheet_headers(header),
                rows_path=version / ROWS,
            )
        )
    return metas


def inspect_table_records(
    job_directory: Path,
    *,
    row_delta: float = TABLE_DUP_ROW_DELTA,
    min_overlap: float = TABLE_DUP_JACCARD_MIN,
    sample_modulus: int = TABLE_DUP_SAMPLE_MODULUS,
) -> tuple[list[BulkTable], list[DuplicateTablePair]]:
    """Find bulk table records and near-duplicate table record pairs in one job directory."""
    if not (0.0 < min_overlap <= 1.0):
        raise ValueError(f"near-duplicate overlap threshold must be in (0, 1], got {min_overlap}")
    if row_delta < 0.0:
        raise ValueError(f"row-count tolerance must be non-negative, got {row_delta}")

    metas = _load_table_metas(job_directory)
    bulk = sorted(
        (
            BulkTable(meta.record, meta.source_file, meta.rows, meta.cells)
            for meta in metas
            if meta.bulk
        ),
        key=lambda item: (-item.rows, item.record),
    )

    by_headers: dict[SheetHeaders, list[_TableMeta]] = {}
    for meta in metas:
        if meta.rows > 0 and any(meta.headers):
            by_headers.setdefault(meta.headers, []).append(meta)

    candidate_pairs: list[tuple[_TableMeta, _TableMeta]] = []
    to_sample: dict[str, _TableMeta] = {}
    for group in by_headers.values():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda item: item.record)
        for i, left in enumerate(ordered):
            for right in ordered[i + 1 :]:
                if row_counts_within_tolerance(left.rows, right.rows, tolerance=row_delta):
                    candidate_pairs.append((left, right))
                    to_sample[left.record] = left
                    to_sample[right.record] = right

    samples: dict[str, Counter[int]] = {
        record_id: sample_row_hashes(iter_table_rows(meta.rows_path), modulus=sample_modulus)[0]
        for record_id, meta in to_sample.items()
    }

    duplicates: list[DuplicateTablePair] = []
    for left, right in candidate_pairs:
        overlap = sample_jaccard(samples[left.record], samples[right.record])
        if overlap >= min_overlap:
            duplicates.append(DuplicateTablePair(left.record, right.record, overlap))

    duplicates.sort(key=lambda pair: (-pair.overlap, pair.left, pair.right))
    return bulk, duplicates


def table_guard_summary(job_directory: Path, *, limit: int = 10) -> dict[str, dict[str, object]]:
    """Bounded `bulk_tables` and `duplicate_tables` warning summaries for a job directory."""
    bulk, duplicates = inspect_table_records(job_directory)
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
            "sample_modulus": TABLE_DUP_SAMPLE_MODULUS,
            "count": len(duplicates),
            "pairs": [pair.to_dict() for pair in duplicates[:limit]],
            "not_listed": max(0, len(duplicates) - limit),
        },
    }
