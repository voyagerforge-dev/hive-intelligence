"""Bulk-table and near-duplicate table guard tests. All spreadsheets are synthetic."""
from __future__ import annotations

import json
import os
import threading
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import yaml

from hive.ingest import records as store_files
from hive.ingest.cli import main
from hive.ingest.jobs import JobStore
from hive.ingest.scan import scan_folder
from hive.ingest.sheets.extract import extract_sheets
from hive.ingest.sheets.guard import (
    BULK_TABLE_ROWS,
    TABLE_DUP_JACCARD_MIN,
    TABLE_DUP_ROW_DELTA,
    TABLE_DUP_SKETCH_SIZE,
    inspect_table_records,
    iter_table_rows,
    normalized_row_hash,
    row_counts_within_tolerance,
    sketch_rows,
    table_guard_summary,
    table_sketch,
)
from hive.ingest.sheets.record import build
from hive.ingest.summary import LIST_LIMIT, coverage
from tests.ingest import builders as b
from tests.ingest import xlsxbuild as x
from tests.ingest.test_server import drive


def _csv_bytes(data_rows: int, *, prefix: str = "item", extra_top: str | None = None) -> bytes:
    lines = ["Code,Name,Amount"]
    if extra_top is not None:
        lines.append(extra_top)
    lines.extend(f"{prefix}-{idx:06d},Widget {prefix} {idx},{idx * 10}" for idx in range(data_rows))
    return ("\n".join(lines) + "\n").encode("utf-8")


def _pin_csv_as_table(folder: Path) -> None:
    b.write(folder / "hive-ingest-routing.toml", '[[pin]]\npath = "*.csv"\nhandler = "table"\n')


def _write_synthetic_table_record(
    job_dir: Path,
    name: str,
    version: str,
    *,
    source_file: str,
    headers: list[str],
    row_count: int,
    prefix: str,
    extra_first_row: dict[str, str] | None = None,
    sha256: str = "a" * 64,
    kind: str = "table",
) -> Path:
    """Write a synthetic table or mapping record directly to disk without holding all rows."""
    target = job_dir / f"{kind}s" / name / version
    target.mkdir(parents=True, exist_ok=True)
    cite = f"acme/{kind}/{name}@{version}"
    data_count = max(0, row_count - (1 if headers else 0))
    cells_per_row = max(1, len(headers))
    cell_count = row_count * cells_per_row
    cols = {chr(ord("A") + i): col for i, col in enumerate(headers)}
    sheet_headers = [{"row": 1, "found_by": "names", "columns": cols}] if headers else []
    counts: dict[str, int | bool] = {
        "sheets": 1,
        "rows": row_count,
        "cells": cell_count,
        "field_rows": 0,
        "pairs": 0,
        "pairs_not_applicable": 0,
        "title_rows": 0,
        "open_questions": 0,
        "bulk": row_count > BULK_TABLE_ROWS,
    }
    record_yaml = {
        "type": f"{kind}-record",
        "id": f"acme/{kind}/{name}",
        "version": version,
        "cite": cite,
        "source": {
            "files": [source_file],
            "sha256": sha256,
            "size": 100,
            "format": "csv",
            "family": name,
            "file_version": None,
        },
        "extracted": "2026-01-01T00:00:00+00:00",
        "checked": {"sheets": [1, 1], "cells": [cell_count, cell_count], "pairs": [0, 0]},
        "elements": {"recorded": row_count + 1, "left out": 0, "gap": 0},
        "decisions": {},
        "counts": counts,
        "sheets": [
            {
                "id": "csv",
                "cite": f"{cite}#csv",
                "name": "(csv)",
                "state": "visible",
                "rows": row_count,
                "cells": cell_count,
                "field_rows": 0,
                "pairs": 0,
                "pairs_not_applicable": 0,
                "title_rows": 0,
                "merged_ranges": 0,
                "hidden_rows": 0,
                "hidden_columns": [],
                "headers": sheet_headers,
            }
        ],
        "notes": [],
    }
    (target / store_files.RECORD).write_text(
        store_files.header_text(record_yaml), encoding="utf-8"
    )
    with (target / store_files.ROWS).open("w", encoding="utf-8") as handle:
        row_num = 1
        if headers:
            header_row = {
                "id": f"{cite}#csv.r{row_num}",
                "sheet": "(csv)",
                "row": row_num,
                "kind": "header",
                "fields": cols,
            }
            handle.write(json.dumps(header_row) + "\n")
            row_num += 1
        written_data = 0
        if extra_first_row is not None and written_data < data_count:
            entry = {
                "id": f"{cite}#csv.r{row_num}",
                "sheet": "(csv)",
                "row": row_num,
                "kind": "row",
                "fields": extra_first_row,
            }
            handle.write(json.dumps(entry) + "\n")
            row_num += 1
            written_data += 1
        for idx in range(data_count - written_data):
            fields = (
                {headers[0]: f"{prefix}-{idx:06d}", headers[1]: f"Item {prefix} {idx}",
                 headers[2]: str(idx * 10)}
                if len(headers) == 3
                else {col: f"{prefix}-{idx}-{i}" for i, col in enumerate(headers or ["A"])}
            )
            entry = {
                "id": f"{cite}#csv.r{row_num}",
                "sheet": "(csv)",
                "row": row_num,
                "kind": "row",
                "fields": fields,
            }
            handle.write(json.dumps(entry) + "\n")
            row_num += 1
    (target / store_files.LEDGER).write_text(
        json.dumps({"id": f"{cite}#csv", "kind": "sheet", "state": "recorded"}) + "\n",
        encoding="utf-8",
    )
    return target


# -- bulk flag boundary -------------------------------------------------------------------------

def test_bulk_flag_boundary_10000_is_not_bulk_and_10001_is_bulk(tmp_path):
    store = JobStore(tmp_path / "jobs")
    folder = tmp_path / "in"
    # 1 header row + 9,999 data rows = exactly 10,000 rows (not bulk).
    b.write(folder / "exact-limit.csv", _csv_bytes(BULK_TABLE_ROWS - 1, prefix="limit"))
    # 1 header row + 10,000 data rows = 10,001 rows (bulk).
    b.write(folder / "over-limit.csv", _csv_bytes(BULK_TABLE_ROWS, prefix="over"))
    _pin_csv_as_table(folder)

    job = scan_folder(folder, store)["job"]
    extracted = extract_sheets(store, job, namespace="acme")

    assert extracted["extracted"] == 2
    assert extracted["failed"]["count"] == 0
    assert extracted["gaps"]["count"] == 0

    by_path = {row["path"]: row for row in extracted["records"]["listed"]}
    exact_row = by_path["exact-limit.csv"]
    over_row = by_path["over-limit.csv"]
    assert exact_row["rows"] == BULK_TABLE_ROWS
    assert exact_row["bulk"] is False
    assert over_row["rows"] == BULK_TABLE_ROWS + 1
    assert over_row["bulk"] is True

    # Content check and full row storage remain intact for both records.
    for path_name, expected_rows in (
        ("exact-limit.csv", BULK_TABLE_ROWS),
        ("over-limit.csv", BULK_TABLE_ROWS + 1),
    ):
        record_dir = store.directory / job / by_path[path_name]["directory"]
        header = yaml.safe_load((record_dir / "record.yaml").read_text(encoding="utf-8"))
        assert header["counts"]["rows"] == expected_rows
        assert header["counts"]["bulk"] is (expected_rows > BULK_TABLE_ROWS)
        assert header["checked"]["cells"] == [expected_rows * 3, expected_rows * 3]
        with (record_dir / "rows.jsonl").open(encoding="utf-8") as handle:
            stored_rows = sum(1 for line in handle if line.strip())
        assert stored_rows == expected_rows

    # Only the 10,001-row table is reported in bulk_tables.
    expected_bulk = {
        "threshold": BULK_TABLE_ROWS,
        "count": 1,
        "listed": [
            {
                "record": over_row["record"],
                "source_file": "over-limit.csv",
                "rows": BULK_TABLE_ROWS + 1,
                "cells": (BULK_TABLE_ROWS + 1) * 3,
            }
        ],
        "not_listed": 0,
    }
    assert extracted["bulk_tables"] == expected_bulk
    assert coverage(store, job)["bulk_tables"] == expected_bulk


def test_multi_sheet_table_bulk_boundary_counts_total_rows():
    half = BULK_TABLE_ROWS // 2
    at_limit = x.package({
        "PartA": x.worksheet(x.data([["ID", "Value"], *([i, f"a-{i}"] for i in range(half - 1))])),
        "PartB": x.worksheet(x.data([["ID", "Value"], *([i, f"b-{i}"] for i in range(half - 1))])),
    })
    over_limit = x.package({
        "PartA": x.worksheet(x.data([["ID", "Value"], *([i, f"a-{i}"] for i in range(half - 1))])),
        "PartB": x.worksheet(x.data([["ID", "Value"], *([i, f"b-{i}"] for i in range(half))])),
    })

    rec_at = build(at_limit, "xlsx", "acme/table/at-limit@v1", "table")
    rec_over = build(over_limit, "xlsx", "acme/table/over-limit@v1", "table")

    assert rec_at.counts["rows"] == BULK_TABLE_ROWS
    assert rec_at.counts["bulk"] is False
    assert rec_over.counts["rows"] == BULK_TABLE_ROWS + 1
    assert rec_over.counts["bulk"] is True
    assert len(rec_over.rows) == BULK_TABLE_ROWS + 1


def test_mapping_record_over_bulk_threshold_is_not_flagged_bulk():
    lines = ["Source Field,Target Field"] + [f"field_{i},target_{i}" for i in range(BULK_TABLE_ROWS)]
    data = ("\n".join(lines) + "\n").encode("utf-8")
    record = build(data, "csv", "acme/mapping/large-map@v1", "mapping")
    assert record.counts["rows"] == BULK_TABLE_ROWS + 1
    assert "bulk" not in record.counts


# -- near-duplicate detection -------------------------------------------------------------------

def test_near_duplicate_exact_copy_matches(tmp_path):
    store = JobStore(tmp_path / "jobs")
    folder = tmp_path / "in"
    payload = _csv_bytes(3_000, prefix="order")
    # Different filenames produce two table records; CRLF vs LF ensures different sha256 so the
    # streamed sampled-hash Jaccard path is exercised directly.
    b.write(folder / "orders-a.csv", payload)
    b.write(folder / "orders-b.csv", payload.replace(b"\n", b"\r\n"))
    _pin_csv_as_table(folder)

    job = scan_folder(folder, store)["job"]
    extracted = extract_sheets(store, job, namespace="acme")

    assert extracted["extracted"] == 2
    dups = extracted["duplicate_tables"]
    assert dups["threshold"] == TABLE_DUP_JACCARD_MIN
    assert dups["row_count_tolerance"] == TABLE_DUP_ROW_DELTA
    assert dups["sketch_size"] == TABLE_DUP_SKETCH_SIZE
    assert dups["count"] == 1
    assert dups["not_listed"] == 0
    (pair,) = dups["pairs"]
    assert pair["left"].startswith("acme/table/orders-a@")
    assert pair["right"].startswith("acme/table/orders-b@")
    assert pair["overlap"] == 1.0
    assert coverage(store, job)["duplicate_tables"] == dups


def test_near_duplicate_copy_with_one_row_added_matches(tmp_path):
    store = JobStore(tmp_path / "jobs")
    folder = tmp_path / "in"
    extra_line = "extra-00000,Added Row 0,0"

    # Insert the extra row at the top so every existing row shifts its row number by +1.
    b.write(folder / "ledger-base.csv", _csv_bytes(3_000, prefix="entry"))
    b.write(folder / "ledger-plus-one.csv", _csv_bytes(3_000, prefix="entry", extra_top=extra_line))
    _pin_csv_as_table(folder)

    job = scan_folder(folder, store)["job"]
    extracted = extract_sheets(store, job, namespace="acme")

    assert extracted["extracted"] == 2
    dups = extracted["duplicate_tables"]
    assert dups["count"] == 1
    (pair,) = dups["pairs"]
    assert pair["left"].startswith("acme/table/ledger-base@")
    assert pair["right"].startswith("acme/table/ledger-plus-one@")
    assert TABLE_DUP_JACCARD_MIN <= pair["overlap"] <= 1.0
    assert coverage(store, job)["duplicate_tables"] == dups


def test_equal_headers_with_different_data_does_not_match(tmp_path):
    store = JobStore(tmp_path / "jobs")
    folder = tmp_path / "in"
    b.write(folder / "north-items.csv", _csv_bytes(3_000, prefix="north"))
    b.write(folder / "south-items.csv", _csv_bytes(3_000, prefix="south"))
    _pin_csv_as_table(folder)

    job = scan_folder(folder, store)["job"]
    extracted = extract_sheets(store, job, namespace="acme")

    assert extracted["extracted"] == 2
    assert extracted["duplicate_tables"]["count"] == 0
    assert extracted["duplicate_tables"]["pairs"] == []
    assert coverage(store, job)["duplicate_tables"]["count"] == 0


def test_incremental_extract_sheets_flags_duplicate_against_prior_record(tmp_path):
    store = JobStore(tmp_path / "jobs")
    folder = tmp_path / "in"
    payload = _csv_bytes(3_000, prefix="inc")
    b.write(folder / "first.csv", payload)
    b.write(folder / "second.csv", payload.replace(b"\n", b"\r\n"))
    _pin_csv_as_table(folder)

    job = scan_folder(folder, store)["job"]
    first = extract_sheets(store, job, namespace="acme", paths=["first.csv"])
    assert first["duplicate_tables"]["count"] == 0

    second = extract_sheets(store, job, namespace="acme", paths=["second.csv"])
    assert second["duplicate_tables"]["count"] == 1
    (pair,) = second["duplicate_tables"]["pairs"]
    assert pair["left"].startswith("acme/table/first@")
    assert pair["right"].startswith("acme/table/second@")
    assert pair["overlap"] == 1.0


def test_row_count_tolerance_and_non_matching_guards(tmp_path):
    assert row_counts_within_tolerance(100, 101) is True
    assert row_counts_within_tolerance(100, 99) is True
    assert row_counts_within_tolerance(1_000, 990) is True
    assert row_counts_within_tolerance(1_000, 989) is False
    assert row_counts_within_tolerance(1_000, 1_011) is False
    assert row_counts_within_tolerance(0, 0) is False
    # Small tables: a difference of one row always counts, two rows count only from 200 rows up.
    assert row_counts_within_tolerance(50, 51) is True
    assert row_counts_within_tolerance(50, 52) is False
    assert row_counts_within_tolerance(1, 2) is True
    assert row_counts_within_tolerance(150, 152) is False
    assert row_counts_within_tolerance(200, 202) is True

    job_dir = tmp_path / "job"
    # Row count differs by more than 1 percent -> not a near-duplicate.
    _write_synthetic_table_record(
        job_dir, "a-copy", "v1", source_file="a.csv",
        headers=["ID", "Name", "Amount"], row_count=3_001, prefix="shared", sha256="1" * 64,
    )
    _write_synthetic_table_record(
        job_dir, "b-longer", "v1", source_file="b.csv",
        headers=["ID", "Name", "Amount"], row_count=3_050, prefix="shared", sha256="2" * 64,
    )
    # Different headers -> not a near-duplicate.
    _write_synthetic_table_record(
        job_dir, "c-other-cols", "v1", source_file="c.csv",
        headers=["ID", "Title", "Amount"], row_count=3_001, prefix="shared", sha256="3" * 64,
    )
    # Unrelated headerless tables -> no false positive.
    _write_synthetic_table_record(
        job_dir, "d-nohdr-1", "v1", source_file="d1.csv",
        headers=[], row_count=3_000, prefix="plain", sha256="4" * 64,
    )
    _write_synthetic_table_record(
        job_dir, "d-nohdr-2", "v1", source_file="d2.csv",
        headers=[], row_count=3_000, prefix="unrelated", sha256="5" * 64,
    )
    # Small tables with different data -> no false positive.
    _write_synthetic_table_record(
        job_dir, "e-tiny-1", "v1", source_file="e1.csv",
        headers=["Code", "Label", "Score"], row_count=5, prefix="tinyalpha", sha256="6" * 64,
    )
    _write_synthetic_table_record(
        job_dir, "e-tiny-2", "v1", source_file="e2.csv",
        headers=["Code", "Label", "Score"], row_count=5, prefix="tinybeta", sha256="7" * 64,
    )

    bulk, dups, skipped = inspect_table_records(job_dir)
    assert bulk == []
    assert dups == []
    assert skipped == []


# -- headerless tables, mapping records and unreadable records ----------------------------------

def test_headerless_copies_are_reported_and_unrelated_ones_are_not(tmp_path):
    copies = _guard_pair(tmp_path / "copies", 500, 500, headers=[])
    assert [(pair.kind, pair.overlap) for pair in copies] == [("table", 1.0)]
    unrelated = _guard_pair(
        tmp_path / "unrelated", 500, 500, headers=[], left_prefix="alpha", right_prefix="beta"
    )
    assert unrelated == []


def test_headerless_group_over_the_cap_is_skipped_and_reported(tmp_path):
    job_dir = tmp_path / "job"
    for idx in range(101):
        _write_synthetic_table_record(
            job_dir, f"dump-{idx:03d}", "v1", source_file=f"dump-{idx:03d}.csv", headers=[],
            row_count=20, prefix="same", sha256=f"{idx:064x}",
        )

    skipped = table_guard_summary(job_dir)["duplicate_scan_skipped"]

    assert skipped["count"] == 1
    (group,) = skipped["listed"]
    assert (group["kind"], group["tables"], group["columns"]) == ("table", 101, [])


def test_headerless_csv_copies_are_reported_end_to_end(tmp_path):
    store = JobStore(tmp_path / "jobs")
    folder = tmp_path / "in"
    payload = "".join(f"{i},{i * 7},{i * 13}\n" for i in range(1, 501)).encode("utf-8")
    b.write(folder / "readings-a.csv", payload)
    b.write(folder / "readings-b.csv", payload.replace(b"\n", b"\r\n"))
    _pin_csv_as_table(folder)

    job = scan_folder(folder, store)["job"]
    extracted = extract_sheets(store, job, namespace="acme")

    assert extracted["extracted"] == 2
    (pair,) = extracted["duplicate_tables"]["pairs"]
    assert (pair["kind"], pair["overlap"]) == ("table", 1.0)


def test_mapping_copy_is_reported_with_its_kind(tmp_path):
    dups = _guard_pair(tmp_path, 300, 300, left_kind="mapping", right_kind="mapping")
    assert [(pair.kind, pair.left, pair.right, pair.overlap) for pair in dups] == [
        ("mapping", "acme/mapping/left@v1", "acme/mapping/right@v1", 1.0)
    ]


def test_mapping_copy_with_one_row_added_is_reported(tmp_path):
    extra = {"ID": "inserted-0", "Name": "Inserted", "Amount": "99"}
    dups = _guard_pair(
        tmp_path, 50, 51, right_extra_first_row=extra, left_kind="mapping", right_kind="mapping"
    )
    assert [(pair.kind, pair.overlap) for pair in dups] == [("mapping", pytest.approx(49 / 50))]


def test_mapping_record_is_never_compared_with_a_table_record(tmp_path):
    assert _guard_pair(tmp_path, 300, 300, left_kind="mapping", right_kind="table") == []


def test_mapping_records_are_not_flagged_bulk(tmp_path):
    job_dir = tmp_path / "job"
    _write_synthetic_table_record(
        job_dir, "big-map", "v1", source_file="map.csv", headers=["ID", "Name", "Amount"],
        row_count=BULK_TABLE_ROWS + 1, prefix="big", kind="mapping",
    )
    assert table_guard_summary(job_dir)["bulk_tables"]["count"] == 0


def test_mapping_and_table_with_equal_names_keep_separate_sketches(tmp_path):
    job_dir = tmp_path / "job"
    for kind, prefix in (("table", "tbl"), ("mapping", "map")):
        for name in ("one", "two"):
            _write_synthetic_table_record(
                job_dir, name, "v1", source_file=f"{name}.csv", headers=["ID", "Name", "Amount"],
                row_count=40, prefix=prefix, sha256=("1" if name == "one" else "2") * 64, kind=kind,
            )

    summary = table_guard_summary(job_dir)

    assert sorted(pair["kind"] for pair in summary["duplicate_tables"]["pairs"]) == [
        "mapping", "table",
    ]
    assert len(list((job_dir / "sketches").rglob("*.json"))) == 4


def test_mapping_workbooks_are_reported_end_to_end(tmp_path):
    store = JobStore(tmp_path / "jobs")
    folder = tmp_path / "in"
    lines = ["Source Field,Target Field"] + [f"field_{i},target_{i}" for i in range(60)]
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    b.write(folder / "acme-mapping.csv", payload)
    b.write(folder / "acme-mapping-final.csv", payload.replace(b"\n", b"\r\n"))
    b.write(folder / "hive-ingest-routing.toml", '[[pin]]\npath = "*.csv"\nhandler = "mapping"\n')

    job = scan_folder(folder, store)["job"]
    extracted = extract_sheets(store, job, namespace="acme")

    assert extracted["extracted"] == 2
    (pair,) = extracted["duplicate_tables"]["pairs"]
    assert pair["kind"] == "mapping"
    assert pair["overlap"] == 1.0
    assert extracted["bulk_tables"]["count"] == 0
    assert coverage(store, job)["duplicate_tables"] == extracted["duplicate_tables"]


def test_unreadable_records_are_listed_as_skipped_and_others_still_compared(tmp_path):
    job_dir = tmp_path / "job"
    headers = ["ID", "Name", "Amount"]
    for name in ("a-copy", "b-copy"):
        _write_synthetic_table_record(
            job_dir, name, "v1", source_file=f"{name}.csv", headers=headers, row_count=40,
            prefix="same", sha256=name[0] * 64,
        )
    corrupt = _write_synthetic_table_record(
        job_dir, "c-corrupt", "v1", source_file="c.csv", headers=headers, row_count=40,
        prefix="same", sha256="c" * 64,
    )
    (corrupt / "rows.jsonl").write_text("{not json\n", encoding="utf-8")
    missing = _write_synthetic_table_record(
        job_dir, "d-missing", "v1", source_file="d.csv", headers=headers, row_count=40,
        prefix="same", sha256="d" * 64,
    )
    (missing / "rows.jsonl").unlink()

    summary = table_guard_summary(job_dir)

    assert summary["duplicate_tables"]["count"] == 1
    (pair,) = summary["duplicate_tables"]["pairs"]
    assert (pair["left"], pair["right"]) == ("acme/table/a-copy@v1", "acme/table/b-copy@v1")
    skipped = summary["duplicate_scan_skipped"]
    assert skipped["count"] == 2
    assert {item["record"] for item in skipped["listed"]} == {
        "acme/table/c-corrupt@v1", "acme/table/d-missing@v1",
    }
    assert all("could not be read" in item["reason"] for item in skipped["listed"])
    assert table_guard_summary(job_dir) == summary


def test_records_without_data_rows_have_nothing_to_compare(tmp_path):
    job_dir = tmp_path / "job"
    headers = ["ID", "Name", "Amount"]
    for name in ("empty-a", "empty-b"):
        _write_synthetic_table_record(
            job_dir, name, "v1", source_file=f"{name}.csv", headers=headers, row_count=0,
            prefix="none",
        )
    for name in ("header-only-a", "header-only-b"):
        _write_synthetic_table_record(
            job_dir, name, "v1", source_file=f"{name}.csv", headers=headers, row_count=1,
            prefix="none",
        )

    summary = table_guard_summary(job_dir)

    assert summary["duplicate_tables"]["count"] == 0
    assert summary["duplicate_scan_skipped"]["count"] == 0


def test_single_data_row_copies_are_compared(tmp_path):
    dups = _guard_pair(tmp_path, 1, 1, headers=[])
    assert [pair.overlap for pair in dups] == [1.0]


def test_multi_sheet_workbook_copies_are_reported_end_to_end(tmp_path):
    store = JobStore(tmp_path / "jobs")
    folder = tmp_path / "in"
    sheets = {
        "PartA": x.worksheet(x.data([["ID", "Value"], *([i, f"a-{i}"] for i in range(40))])),
        "PartB": x.worksheet(x.data([["Code", "Label"], *([i, f"b-{i}"] for i in range(40))])),
    }
    b.write(folder / "book-one.xlsx", x.package(sheets))
    b.write(folder / "book-two.xlsx", x.package(sheets))
    b.write(folder / "hive-ingest-routing.toml", '[[pin]]\npath = "*.xlsx"\nhandler = "table"\n')

    job = scan_folder(folder, store)["job"]
    extracted = extract_sheets(store, job, namespace="acme")

    assert extracted["extracted"] == 2
    (pair,) = extracted["duplicate_tables"]["pairs"]
    assert (pair["kind"], pair["overlap"]) == ("table", 1.0)


# -- streaming memory guarantee -----------------------------------------------------------------

def test_detection_streams_rows_without_holding_full_table_in_memory(tmp_path, monkeypatch):
    job_dir = tmp_path / "job"
    rows_total = 15_001
    path_a = _write_synthetic_table_record(
        job_dir, "dump-a", "v1", source_file="dump-a.csv",
        headers=["ID", "Name", "Amount"], row_count=rows_total, prefix="bulkrow", sha256="a" * 64,
    )
    path_b = _write_synthetic_table_record(
        job_dir, "dump-b", "v1", source_file="dump-b.csv",
        headers=["ID", "Name", "Amount"], row_count=rows_total + 1, prefix="bulkrow",
        extra_first_row={"ID": "inserted-0", "Name": "Inserted", "Amount": "99"},
        sha256="b" * 64,
    )
    rows_files = {(path_a / "rows.jsonl").resolve(), (path_b / "rows.jsonl").resolve()}
    total_jsonl_bytes = sum(p.stat().st_size for p in rows_files)
    assert total_jsonl_bytes > 2_000_000

    # Forbid bulk-loading rows.jsonl via read_lines, read_text, read_bytes, or readlines.
    def forbid_read_lines(path: Path):
        if path.resolve() in rows_files:
            raise AssertionError("table guard must stream rows.jsonl, not call read_lines")
        return original_read_lines(path)

    original_read_lines = store_files.read_lines
    original_read_text = Path.read_text
    original_read_bytes = Path.read_bytes

    def forbid_read_text(self: Path, *args, **kwargs):
        if self.resolve() in rows_files:
            raise AssertionError("table guard must stream rows.jsonl, not call read_text")
        return original_read_text(self, *args, **kwargs)

    def forbid_read_bytes(self: Path, *args, **kwargs):
        if self.resolve() in rows_files:
            raise AssertionError("table guard must stream rows.jsonl, not call read_bytes")
        return original_read_bytes(self, *args, **kwargs)

    monkeypatch.setattr(store_files, "read_lines", forbid_read_lines)
    monkeypatch.setattr(Path, "read_text", forbid_read_text)
    monkeypatch.setattr(Path, "read_bytes", forbid_read_bytes)

    tracemalloc.start()
    try:
        bulk, dups, _ = inspect_table_records(job_dir)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(bulk) == 2
    assert len(dups) == 1
    assert dups[0].overlap >= TABLE_DUP_JACCARD_MIN
    # Peak memory during streaming detection stays a small fraction of the raw JSONL files.
    assert peak_bytes < total_jsonl_bytes // 4


def test_sketch_rows_streams_generator_and_keeps_the_smallest_distinct_hashes():
    def stream_rows():
        yield {"kind": "header", "fields": {"A": "ID", "B": "Name", "C": "Amount"}}
        for idx in range(10_000):
            yield {
                "kind": "row",
                "fields": {"ID": f"id-{idx:06d}", "Name": f"Row {idx}", "Amount": str(idx)},
            }
        yield {"kind": "row", "fields": {"ID": "id-000007", "Name": "Row 7", "Amount": "7"}}

    expected = sorted(
        {digest for row in stream_rows() if (digest := normalized_row_hash(row)) is not None}
    )[:TABLE_DUP_SKETCH_SIZE]
    assert len(expected) == TABLE_DUP_SKETCH_SIZE
    assert sketch_rows(stream_rows()) == tuple(expected)


def test_sketch_rows_keeps_every_row_of_a_small_table():
    rows = [{"kind": "row", "fields": {"ID": f"id-{idx}"}} for idx in range(20)]
    assert len(sketch_rows(rows)) == 20


# -- small and large near-duplicates ------------------------------------------------------------

def _guard_pair(
    tmp_path: Path,
    left_rows: int,
    right_rows: int,
    *,
    left_prefix: str = "same",
    right_prefix: str = "same",
    right_extra_first_row: dict[str, str] | None = None,
    headers: list[str] | None = None,
    left_kind: str = "table",
    right_kind: str = "table",
):
    job_dir = tmp_path / "job"
    headers = ["ID", "Name", "Amount"] if headers is None else headers
    _write_synthetic_table_record(
        job_dir, "left", "v1", source_file="left.csv", headers=headers, row_count=left_rows,
        prefix=left_prefix, sha256="1" * 64, kind=left_kind,
    )
    _write_synthetic_table_record(
        job_dir, "right", "v1", source_file="right.csv", headers=headers, row_count=right_rows,
        prefix=right_prefix, extra_first_row=right_extra_first_row, sha256="2" * 64,
        kind=right_kind,
    )
    return inspect_table_records(job_dir)[1]


def test_identical_small_tables_match(tmp_path):
    dups = _guard_pair(tmp_path, 20, 20)
    assert [pair.overlap for pair in dups] == [1.0]


def test_small_table_with_one_row_added_matches(tmp_path):
    extra = {"ID": "inserted-0", "Name": "Inserted", "Amount": "99"}
    dups = _guard_pair(tmp_path, 200, 201, right_extra_first_row=extra)
    # 199 shared data rows out of 200 distinct rows: every row hash is kept, so the overlap is exact.
    assert [pair.overlap for pair in dups] == [pytest.approx(199 / 200)]


def test_fifty_row_table_with_one_row_added_matches(tmp_path):
    extra = {"ID": "inserted-0", "Name": "Inserted", "Amount": "99"}
    dups = _guard_pair(tmp_path, 50, 51, right_extra_first_row=extra)
    assert [pair.overlap for pair in dups] == [pytest.approx(49 / 50)]


def test_fifty_row_table_with_two_rows_added_is_not_close_enough(tmp_path):
    extra = {"ID": "inserted-0", "Name": "Inserted", "Amount": "99"}
    # The extra rows keep the overlap at 49/51, above the threshold: only the row count rejects it.
    assert _guard_pair(tmp_path, 50, 52, right_extra_first_row=extra) == []


def test_small_tables_with_equal_headers_and_different_data_do_not_match(tmp_path):
    assert _guard_pair(tmp_path, 50, 50, left_prefix="alpha", right_prefix="beta") == []


def test_large_identical_tables_match(tmp_path):
    dups = _guard_pair(tmp_path, 5_000, 5_000)
    assert [pair.overlap for pair in dups] == [1.0]


# -- sketch cache -------------------------------------------------------------------------------

def _forbid_opening(monkeypatch, *rows_paths: Path) -> None:
    forbidden = {p.resolve() for p in rows_paths}
    original_open = Path.open

    def guarded_open(self: Path, *args, **kwargs):
        if self.resolve() in forbidden:
            raise AssertionError(f"{self} must not be opened: its sketch is cached")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)


def _two_similar_tables(job_dir: Path) -> tuple[Path, Path]:
    left = _write_synthetic_table_record(
        job_dir, "left", "v1", source_file="left.csv", headers=["ID", "Name", "Amount"],
        row_count=300, prefix="same", sha256="1" * 64,
    )
    right = _write_synthetic_table_record(
        job_dir, "right", "v1", source_file="right.csv", headers=["ID", "Name", "Amount"],
        row_count=300, prefix="same", sha256="2" * 64,
    )
    return left, right


def test_second_summary_reads_cached_sketches_and_not_rows(tmp_path, monkeypatch):
    job_dir = tmp_path / "job"
    left, right = _two_similar_tables(job_dir)

    first = table_guard_summary(job_dir)
    assert first["duplicate_tables"]["count"] == 1

    _forbid_opening(monkeypatch, left / "rows.jsonl", right / "rows.jsonl")
    assert table_guard_summary(job_dir) == first


def test_sketch_cache_stays_outside_the_record(tmp_path):
    job_dir = tmp_path / "job"
    left, right = _two_similar_tables(job_dir)
    before = {p.name for p in left.iterdir()}

    table_guard_summary(job_dir)

    assert {p.name for p in left.iterdir()} == before
    assert {p.name for p in right.iterdir()} == before
    assert sorted(p.relative_to(job_dir).as_posix() for p in (job_dir / "sketches").rglob("*.json")) == [
        "sketches/tables/left/v1.json",
        "sketches/tables/right/v1.json",
    ]


@pytest.mark.parametrize(
    "damage",
    ["not json", "[]", '{"size": 1000, "hashes": ["x"]}', '{"size": 1000, "hashes": [3, 1]}',
     '{"size": 7, "hashes": [1]}'],
)
def test_corrupt_sketch_cache_is_rebuilt(tmp_path, damage):
    job_dir = tmp_path / "job"
    _two_similar_tables(job_dir)
    first = table_guard_summary(job_dir)
    cache = job_dir / "sketches" / "tables" / "left" / "v1.json"
    good = cache.read_text(encoding="utf-8")
    cache.write_text(damage, encoding="utf-8")

    assert table_guard_summary(job_dir) == first
    assert json.loads(cache.read_text(encoding="utf-8")) == json.loads(good)


def _write_same_headers(job_dir: Path, count: int) -> None:
    for idx in range(count):
        _write_synthetic_table_record(
            job_dir, f"daily-{idx:03d}", "v1", source_file=f"daily-{idx:03d}.csv",
            headers=["ID", "Name", "Amount"], row_count=20, prefix="same", sha256=f"{idx:064x}",
        )


def test_header_group_of_exactly_the_cap_is_compared(tmp_path):
    job_dir = tmp_path / "job"
    _write_same_headers(job_dir, 100)

    summary = table_guard_summary(job_dir)

    # Every one of the 100 * 99 / 2 pairs of identical tables is a near-duplicate.
    assert summary["duplicate_tables"]["count"] == 4_950
    assert summary["duplicate_scan_skipped"] == {
        "max_group": 100, "count": 0, "listed": [], "not_listed": 0,
    }


def test_header_group_over_the_cap_is_skipped_and_reported(tmp_path):
    job_dir = tmp_path / "job"
    _write_same_headers(job_dir, 101)

    summary = table_guard_summary(job_dir)

    assert summary["duplicate_tables"]["count"] == 0
    skipped = summary["duplicate_scan_skipped"]
    assert skipped["max_group"] == 100
    assert skipped["count"] == 1
    (group,) = skipped["listed"]
    assert group["tables"] == 101
    assert group["columns"] == ["ID", "Name", "Amount"]
    assert "100" in group["reason"]


def test_skipped_group_is_reported_by_extract_and_coverage(tmp_path):
    store = JobStore(tmp_path / "jobs")
    folder = tmp_path / "in"
    b.write(folder / "one.csv", _csv_bytes(30, prefix="one"))
    _pin_csv_as_table(folder)
    job = scan_folder(folder, store)["job"]
    _write_same_headers(store.directory / job, 101)

    extracted = extract_sheets(store, job, namespace="acme")
    covered = coverage(store, job)

    for reported in (extracted, covered):
        skipped = reported["duplicate_scan_skipped"]
        assert skipped["max_group"] == 100
        assert skipped["count"] == 1
        (group,) = skipped["listed"]
        assert group["tables"] == 101
        assert group["columns"] == ["ID", "Name", "Amount"]
        assert reported["duplicate_tables"]["count"] == 0


def test_simultaneous_cache_writers_agree_and_leave_one_valid_file(tmp_path):
    job_dir = tmp_path / "job"
    version = _write_synthetic_table_record(
        job_dir, "shared", "v1", source_file="shared.csv", headers=["ID", "Name", "Amount"],
        row_count=300, prefix="same",
    )
    expected = sketch_rows(iter_table_rows(version / "rows.jsonl"))
    barrier = threading.Barrier(8)

    def build() -> tuple[int, ...]:
        barrier.wait()
        return table_sketch(job_dir, version, "2026-01-01T00:00:00+00:00")

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = [f.result() for f in [pool.submit(build) for _ in range(8)]]

    assert results == [expected] * 8
    (cache_file,) = (job_dir / "sketches" / "tables" / "shared").iterdir()
    assert cache_file.name == "v1.json"
    assert tuple(json.loads(cache_file.read_text(encoding="utf-8"))["hashes"]) == expected


def test_changed_extracted_value_invalidates_cached_sketch(tmp_path):
    job_dir = tmp_path / "job"
    left, _ = _two_similar_tables(job_dir)
    assert table_guard_summary(job_dir)["duplicate_tables"]["count"] == 1

    rows = left / "rows.jsonl"
    before = rows.stat()
    rows.write_bytes(rows.read_bytes().replace(b"same-", b"samf-"))
    os.utime(rows, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert rows.stat().st_size == before.st_size
    record = left / "record.yaml"
    record.write_text(
        record.read_text(encoding="utf-8").replace("2026-01-01", "2026-02-02"), encoding="utf-8"
    )

    assert table_guard_summary(job_dir)["duplicate_tables"]["count"] == 0


def test_rewritten_rows_never_reuse_an_old_sketch(tmp_path):
    job_dir = tmp_path / "job"
    _two_similar_tables(job_dir)
    assert table_guard_summary(job_dir)["duplicate_tables"]["count"] == 1

    _write_synthetic_table_record(
        job_dir, "right", "v1", source_file="right.csv", headers=["ID", "Name", "Amount"],
        row_count=300, prefix="other", sha256="2" * 64,
    )

    assert table_guard_summary(job_dir)["duplicate_tables"]["count"] == 0


def test_unwritable_sketch_cache_does_not_fail_the_summary(tmp_path):
    job_dir = tmp_path / "job"
    _two_similar_tables(job_dir)
    (job_dir / "sketches").write_text("a file where the cache directory belongs")

    summary = table_guard_summary(job_dir)

    assert summary["duplicate_tables"]["count"] == 1
    assert summary["duplicate_tables"]["pairs"][0]["overlap"] == 1.0


def test_guard_summary_after_extraction_does_not_reread_rows(tmp_path, monkeypatch):
    store = JobStore(tmp_path / "jobs")
    folder = tmp_path / "in"
    payload = _csv_bytes(3_000, prefix="cached")
    b.write(folder / "first.csv", payload)
    b.write(folder / "second.csv", payload.replace(b"\n", b"\r\n"))
    _pin_csv_as_table(folder)

    job = scan_folder(folder, store)["job"]
    extracted = extract_sheets(store, job, namespace="acme")
    assert extracted["duplicate_tables"]["count"] == 1

    rows_files = list((store.directory / job / "tables").rglob("rows.jsonl"))
    assert len(rows_files) == 2
    _forbid_opening(monkeypatch, *rows_files)
    summary = table_guard_summary(store.directory / job, limit=LIST_LIMIT)
    assert summary["duplicate_tables"] == extracted["duplicate_tables"]
    assert summary["bulk_tables"] == extracted["bulk_tables"]


def test_solo_table_never_opens_rows_jsonl(tmp_path, monkeypatch):
    job_dir = tmp_path / "job"
    rec = _write_synthetic_table_record(
        job_dir, "solo-bulk", "v1", source_file="solo.csv",
        headers=["ID", "Name", "Amount"], row_count=BULK_TABLE_ROWS + 5, prefix="solo",
    )
    rows_path = (rec / "rows.jsonl").resolve()
    original_open = Path.open

    def forbid_rows_open(self: Path, *args, **kwargs):
        if self.resolve() == rows_path:
            raise AssertionError("solo bulk table rows.jsonl should not be opened")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", forbid_rows_open)
    summary = table_guard_summary(job_dir)
    assert summary["bulk_tables"]["count"] == 1
    assert summary["duplicate_tables"]["count"] == 0


def test_bulk_and_duplicate_summaries_are_bounded(tmp_path):
    job_dir = tmp_path / "job"
    for idx in range(12):
        _write_synthetic_table_record(
            job_dir,
            f"dump-{idx:02d}",
            "v1",
            source_file=f"dump-{idx:02d}.csv",
            headers=["ID", "Name", "Amount"],
            row_count=BULK_TABLE_ROWS + 1,
            prefix="same",
            sha256=f"{idx:064x}",
        )

    summary = table_guard_summary(job_dir, limit=10)
    assert summary["bulk_tables"]["count"] == 12
    assert len(summary["bulk_tables"]["listed"]) == 10
    assert summary["bulk_tables"]["not_listed"] == 2
    assert summary["duplicate_tables"]["count"] == 66
    assert len(summary["duplicate_tables"]["pairs"]) == 10
    assert summary["duplicate_tables"]["not_listed"] == 56


# -- CLI and MCP output -------------------------------------------------------------------------

def test_cli_reports_bulk_and_duplicate_warnings_without_blocking(tmp_path, capsys):
    folder = tmp_path / "in"
    base = _csv_bytes(BULK_TABLE_ROWS, prefix="batch")
    b.write(folder / "batch-a.csv", base)
    b.write(
        folder / "batch-b.csv",
        _csv_bytes(BULK_TABLE_ROWS, prefix="batch", extra_top="extra-0,Extra Widget,42"),
    )
    b.write(folder / "other.csv", _csv_bytes(BULK_TABLE_ROWS, prefix="distinct"))
    _pin_csv_as_table(folder)

    jobs = ["--jobs-dir", str(tmp_path / "jobs")]

    def run(*args: str) -> dict:
        assert main([*jobs, *args]) == 0
        return json.loads(capsys.readouterr().out)

    job = run("scan", str(folder))["job"]
    extracted = run("extract-sheets", job, "--namespace", "acme")
    covered = run("coverage", job)

    assert extracted["extracted"] == 3
    assert extracted["bulk_tables"]["count"] == 3
    assert {item["source_file"] for item in extracted["bulk_tables"]["listed"]} == {
        "batch-a.csv", "batch-b.csv", "other.csv",
    }
    assert extracted["duplicate_tables"]["count"] == 1
    (pair,) = extracted["duplicate_tables"]["pairs"]
    assert pair["left"].startswith("acme/table/batch-a@")
    assert pair["right"].startswith("acme/table/batch-b@")
    assert pair["overlap"] >= TABLE_DUP_JACCARD_MIN

    # The coverage job summary reports bulk_tables, duplicate_tables, and unplaced_documents.
    assert "unplaced_documents" in covered["placements"]
    assert covered["bulk_tables"] == extracted["bulk_tables"]
    assert covered["duplicate_tables"] == extracted["duplicate_tables"]


def test_mcp_reports_bulk_and_duplicate_warnings_without_blocking(tmp_path):
    folder = tmp_path / "in"
    b.write(folder / "copy-a.csv", _csv_bytes(BULK_TABLE_ROWS, prefix="mcp"))
    b.write(
        folder / "copy-b.csv",
        _csv_bytes(BULK_TABLE_ROWS, prefix="mcp", extra_top="mcp-extra,Extra Item,99"),
    )
    _pin_csv_as_table(folder)

    _, (_, extracted, covered) = drive(tmp_path / "jobs", [
        ("scan_folder", {"path": str(folder)}),
        ("extract_sheets", lambda out: {"job": out[0]["job"], "namespace": "acme"}),
        ("coverage", lambda out: {"job": out[0]["job"]}),
    ])

    assert extracted["extracted"] == 2
    assert extracted["bulk_tables"]["count"] == 2
    assert {item["source_file"] for item in extracted["bulk_tables"]["listed"]} == {
        "copy-a.csv", "copy-b.csv",
    }
    assert extracted["duplicate_tables"]["count"] == 1
    (pair,) = extracted["duplicate_tables"]["pairs"]
    assert pair["left"].startswith("acme/table/copy-a@")
    assert pair["right"].startswith("acme/table/copy-b@")
    assert pair["overlap"] >= TABLE_DUP_JACCARD_MIN

    assert "unplaced_documents" in covered["placements"]
    assert covered["bulk_tables"] == extracted["bulk_tables"]
    assert covered["duplicate_tables"] == extracted["duplicate_tables"]
