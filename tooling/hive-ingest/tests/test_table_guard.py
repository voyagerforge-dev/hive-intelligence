"""Bulk-table and near-duplicate table guard tests. All spreadsheets are synthetic."""
from __future__ import annotations

import json
import tracemalloc
from pathlib import Path

import yaml

from hiveingest import records as store_files
from hiveingest.cli import main
from hiveingest.jobs import JobStore
from hiveingest.scan import scan_folder
from hiveingest.sheets.extract import extract_sheets
from hiveingest.sheets.guard import (
    BULK_TABLE_ROWS,
    TABLE_DUP_JACCARD_MIN,
    TABLE_DUP_ROW_DELTA,
    TABLE_DUP_SAMPLE_MODULUS,
    inspect_table_records,
    normalized_row_hash,
    row_counts_within_tolerance,
    sample_row_hashes,
    table_guard_summary,
)
from hiveingest.sheets.record import build
from hiveingest.summary import coverage
from tests import builders as b
from tests import xlsxbuild as x
from tests.test_server import drive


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
    bulk: bool | None = None,
) -> Path:
    """Write a synthetic table record directly to disk without holding all rows in a list."""
    target = job_dir / "tables" / name / version
    target.mkdir(parents=True, exist_ok=True)
    cite = f"acme/table/{name}@{version}"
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
        "bulk": (row_count > BULK_TABLE_ROWS) if bulk is None else bulk,
    }
    record_yaml = {
        "type": "table-record",
        "id": f"acme/table/{name}",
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


def _find_divisible_extra_row() -> dict[str, str]:
    """Deterministically find a synthetic row whose normalized hash is divisible by 100."""
    for idx in range(10_000):
        candidate = {
            "Code": f"extra-{idx:05d}",
            "Name": f"Added Row {idx}",
            "Amount": str(idx),
        }
        digest = normalized_row_hash({"kind": "row", "fields": candidate})
        if digest is not None and digest % TABLE_DUP_SAMPLE_MODULUS == 0:
            return candidate
    raise AssertionError("expected a synthetic row divisible by 100")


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
    assert dups["sample_modulus"] == TABLE_DUP_SAMPLE_MODULUS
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
    extra = _find_divisible_extra_row()
    extra_line = f"{extra['Code']},{extra['Name']},{extra['Amount']}"

    # Insert the extra row at the top so every existing row shifts its row number by +1, and
    # pick an added row whose hash is itself divisible by 100 so the sample changes by 1.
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
    assert TABLE_DUP_JACCARD_MIN <= pair["overlap"] < 1.0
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
    # Headerless tables -> never match on empty headers.
    _write_synthetic_table_record(
        job_dir, "d-nohdr-1", "v1", source_file="d1.csv",
        headers=[], row_count=3_000, prefix="plain", sha256="4" * 64,
    )
    _write_synthetic_table_record(
        job_dir, "d-nohdr-2", "v1", source_file="d2.csv",
        headers=[], row_count=3_000, prefix="plain", sha256="5" * 64,
    )
    # Small tables with different data and empty samples -> no false positive.
    _write_synthetic_table_record(
        job_dir, "e-tiny-1", "v1", source_file="e1.csv",
        headers=["Code", "Label", "Score"], row_count=5, prefix="tinyalpha", sha256="6" * 64,
    )
    _write_synthetic_table_record(
        job_dir, "e-tiny-2", "v1", source_file="e2.csv",
        headers=["Code", "Label", "Score"], row_count=5, prefix="tinybeta", sha256="7" * 64,
    )

    bulk, dups = inspect_table_records(job_dir)
    assert bulk == []
    assert dups == []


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
        bulk, dups = inspect_table_records(job_dir)
        _, peak_bytes = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert len(bulk) == 2
    assert len(dups) == 1
    assert dups[0].overlap >= TABLE_DUP_JACCARD_MIN
    # Peak memory during streaming detection stays a small fraction of the raw JSONL files.
    assert peak_bytes < total_jsonl_bytes // 4


def test_sample_row_hashes_streams_generator_and_bounds_sample():
    def stream_rows():
        yield {"kind": "header", "fields": {"A": "ID", "B": "Name", "C": "Amount"}}
        for idx in range(10_000):
            yield {
                "kind": "row",
                "fields": {"ID": f"id-{idx:06d}", "Name": f"Row {idx}", "Amount": str(idx)},
            }

    sampled, data_rows = sample_row_hashes(stream_rows())
    assert data_rows == 10_000
    assert 40 <= sampled.total() <= 200
    assert all(digest % TABLE_DUP_SAMPLE_MODULUS == 0 for digest in sampled)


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
