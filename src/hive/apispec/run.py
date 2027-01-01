"""Build the catalogue, hold it to the hard gate, and publish it only when it passes.

The gate: nothing is unparsed, the record counts equal the parsed counts, and the round-trip
check finds no difference. A run that fails leaves the previous records as they were.
"""
from __future__ import annotations

import contextlib
import json
import logging
import re
import shutil
import tempfile
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from hive.apispec import check as roundtrip
from hive.apispec import readers
from hive.apispec.load import Input, load_files, load_folder
from hive.apispec.model import SourceDocument, SpecError
from hive.apispec.plugins import Plugin, load_plugin
from hive.apispec.redact import omit_credentials
from hive.apispec.render import Output, render

logger = logging.getLogger(__name__)

RUN_RECORD = ".hive-api.run.json"
FAILURE_RECORD = ".hive-api.failed.json"
_SEGMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_SHOWN = 40
_AFTER_NAME = re.compile(r": |#")


class RunError(RuntimeError):
    """The run is refused, or the hard gate failed."""

    def __init__(self, message: str, reason: str = "run_failed",
                 problems: list[str] | None = None):
        self.reason, self.problems = reason, problems or []
        listed = "".join(f"\n  {p}" for p in self.problems[:_SHOWN])
        if len(self.problems) > _SHOWN:
            listed += f"\n  and {len(self.problems) - _SHOWN} more"
        super().__init__(message + listed)

    def by_file(self, names: Iterable[str]) -> dict[str, list[str]]:
        """The problems of each of these input files. Such a problem starts with the name of
        its file and then `: ` or `#`."""
        known = set(names)
        found: dict[str, list[str]] = {}
        for problem in self.problems:
            ends = [m.start() for m in _AFTER_NAME.finditer(problem)]
            name = next((problem[:end] for end in reversed(ends) if problem[:end] in known), None)
            if name is not None:
                found.setdefault(name, []).append(problem)
        return found


@dataclass
class Report:
    counts: dict[str, int] = field(default_factory=dict)
    records: int = 0
    files: int = 0
    skipped: int = 0
    values_left_out: int = 0
    left_out_by_detector: dict[str, int] = field(default_factory=dict)
    gaps: dict[str, int] = field(default_factory=dict)

    def summary(self) -> dict[str, Any]:
        return {"files": self.files, "skipped_files": self.skipped, **self.counts,
                "records": self.records, "values_left_out": self.values_left_out,
                "left_out_by_detector": self.left_out_by_detector,
                "gaps": self.gaps, "round_trip": "passed"}


def _directory(value: str | Path, setting: str) -> Path:
    # `Path("")` is the working directory, so an unset setting is refused before pathlib.
    if not str(value).strip():
        raise RunError(f"{setting} is empty: name the directory")
    return Path(value).expanduser().resolve()


def _prefix(product: str, id_prefix: str | None) -> str:
    if not _SEGMENT.fullmatch(product):
        raise RunError(f"--product {product!r} is not a product name")
    prefix = f"{product}/api" if id_prefix is None else id_prefix
    if not prefix or not all(_SEGMENT.fullmatch(s) for s in prefix.split("/")):
        raise RunError(f"--id-prefix {prefix!r} is not a relative id path")
    return prefix


def read_input(source: Path, plugin: Plugin,
               files: list[tuple[str, str | None]] | None) -> Input:
    """The specifications of a run: what the plug-in hands over, else what the folder holds."""
    supplied = plugin.documents(source)
    if supplied is None:
        return load_files(source, files) if files is not None else load_folder(source)
    if files is not None:
        raise RunError("a plug-in that supplies documents cannot be combined with a file list")
    documents = list(supplied)
    for document in documents:
        if not isinstance(document, SourceDocument) or not document.name or not document.group:
            raise RunError("the plug-in supplied a document without a name and a group")
    return Input(documents=documents, files=len(documents))


def _gate_counts(output: Output) -> None:
    rows = output.manifest
    records = {
        "operations": sum(1 for r in rows if r["kind"] == "endpoint"),
        "modules": sum(1 for r in rows if r["kind"] == "module" and "part_of" not in r),
        "schema_records": sum(1 for r in rows if r["kind"] == "schema" and "part_of" not in r),
        "callouts": sum(r["copies"] for r in rows if r["kind"] == "callout" and "part_of" not in r),
        "specs": sum(1 for r in rows if r["kind"] == "spec" and "part_of" not in r),
    }
    wrong = [f"{kind}: {output.counts[kind]} parsed, {made} in the records"
             for kind, made in records.items() if made != output.counts[kind]]
    if wrong:
        raise RunError("hive apispec: record counts differ from parsed counts:", "count_mismatch",
                       wrong)


def _write(output: Output, directory: Path) -> None:
    for relative, text in output.records.items():
        path = directory / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
    for name, rows in (("manifest.jsonl", output.manifest), ("gaps.jsonl", output.gaps)):
        with (directory / name).open("w", encoding="utf-8", newline="\n") as handle:
            for row in rows:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")


def _record(directory: Path, started: datetime, inputs: dict[str, Any], written: int,
            failure: RunError | None) -> None:
    record = {
        "schema_version": 1, "job": "api_specifications",
        "started_at": started.isoformat(), "finished_at": datetime.now(UTC).isoformat(),
        "input": inputs, "cards_written": written,
        "outcome": "failed" if failure else "ok",
        # Counts by reason only: a diagnostic can quote a specification.
        "failures": {failure.reason: max(1, len(failure.problems))} if failure else {},
    }
    name = FAILURE_RECORD if failure else RUN_RECORD
    try:
        directory.mkdir(parents=True, exist_ok=True)
        pending = directory / f"{name}.tmp"
        pending.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        pending.replace(directory / name)
    except OSError:
        logger.warning("Could not write the run record", exc_info=True)


def _owned(db: Path) -> None:
    """Refuse to replace a `db` directory that this tool did not write."""
    if db.is_symlink() or (db.exists() and not db.is_dir()):
        raise RunError(f"{db} is not a plain directory")
    ours = any((db / name).is_file() for name in (RUN_RECORD, FAILURE_RECORD))
    if db.is_dir() and any(db.iterdir()) and not ours:
        raise RunError(f"{db} holds files that hive apispec did not write. It replaces that "
                       "directory whole, so choose another --out or remove it first")


def build(source: str | Path, out: str | Path, product: str, *, id_prefix: str | None = None,
          plugin_path: str | Path | None = None,
          files: list[tuple[str, str | None]] | None = None) -> Report:
    """Catalogue the specifications of `source` into `<out>/db`.

    `files` limits the run to these paths below `source`, each with the format already proven
    for it, or None. Raises `RunError` when the run is refused or the gate fails.
    """
    started = datetime.now(UTC)
    folder = _directory(source, "--src")
    target = _directory(out, "--out")
    if not folder.is_dir():
        raise RunError(f"--src must name an existing folder of specifications: {folder}")
    db = target / "db"
    if target == folder or folder in target.parents or db == folder or db in folder.parents:
        raise RunError("--out and --src must not lie inside each other")
    prefix = _prefix(product, id_prefix)
    _owned(db)
    inputs: dict[str, Any] = {
        "source": str(folder), "item_count": 0, "product": product, "id_prefix": prefix,
        "plugin": str(plugin_path) if plugin_path else None,
        "files": [list(item) for item in files] if files is not None else None,
    }
    try:
        report = _build(folder, target, db, product, prefix, plugin_path, files, inputs, started)
    except Exception as error:
        failure = error if isinstance(error, RunError) else RunError(str(error))
        # The record marks `db` as ours, so it never goes into a directory that is not.
        with contextlib.suppress(RunError):
            _owned(db)
            _record(db, started, inputs, 0, failure)
        if isinstance(error, SpecError):
            raise failure from error
        raise
    return report


def _build(folder: Path, target: Path, db: Path, product: str, prefix: str,
           plugin_path: str | Path | None, files: list[tuple[str, str | None]] | None,
           inputs: dict[str, Any], started: datetime) -> Report:
    plugin = load_plugin(plugin_path)
    found = read_input(folder, plugin, files)
    inputs["item_count"] = found.files
    cleaned = omit_credentials(found.documents, found.others)
    parsed = readers.read(cleaned.documents, cleaned.others)
    parsed.redactions = cleaned.omitted
    parsed.copies = cleaned.copies
    unparsed = found.unparsed + parsed.unparsed
    if unparsed:
        raise RunError(f"hive apispec: {len(unparsed)} item(s) are unparsed (nothing is skipped "
                       "in silence):", "unparsed", unparsed)
    if not (parsed.operations() or parsed.schemas or parsed.callouts):
        raise RunError(f"hive apispec: no operation, schema or callout in {folder} "
                       f"({found.files} files read)", "empty_input")
    output = render(parsed, product, prefix, plugin, found.skipped)
    _gate_counts(output)
    target.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".hive-api-", dir=target))
    try:
        fresh = staging / "db"
        fresh.mkdir()
        _write(output, fresh)
        # The check reads the specifications again, and the records from disk.
        verdict = roundtrip.check(read_input(folder, plugin, files), fresh, f"{prefix}/db")
        if verdict.problems:
            raise RunError(f"hive apispec: the round-trip check found {len(verdict.problems)} "
                           "difference(s):", "round_trip", verdict.problems)
        if verdict.counts["operations"] != output.counts["operations"]:
            raise RunError("hive apispec: the check counts other operations than the readers",
                           "count_mismatch")
        report = Report(
            counts=output.counts, records=len(output.records), files=found.files,
            skipped=len(found.skipped), values_left_out=len(parsed.redactions),
            left_out_by_detector=dict(sorted(Counter(r.detector for r in parsed.redactions).items())),
            gaps=dict(sorted(Counter(
                flag for row in output.gaps if row["kind"] == "operation"
                for flag in row["gaps"]).items())))
        _record(fresh, started, inputs, report.records, None)
        _owned(db)
        if db.exists():
            db.rename(staging / "previous")
        fresh.rename(db)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return report


def check(source: str | Path, out: str | Path, *,
          plugin_path: str | Path | None = None) -> roundtrip.Report:
    """Run the round-trip check on the records that a build published in `<out>/db`."""
    folder = _directory(source, "--src")
    db = _directory(out, "--out") / "db"
    if not folder.is_dir():
        raise RunError(f"--src must name an existing folder of specifications: {folder}")
    try:
        record = json.loads((db / RUN_RECORD).read_text(encoding="utf-8"))
        inputs = record["input"]
        prefix, listed = inputs["id_prefix"], inputs.get("files")
    except (OSError, ValueError, KeyError) as error:
        raise RunError(f"{db} holds no readable {RUN_RECORD}: build it first") from error
    plugin = load_plugin(plugin_path)
    files = [(name, expected) for name, expected in listed] if listed is not None else None
    verdict = roundtrip.check(read_input(folder, plugin, files), db, f"{prefix}/db")
    if verdict.problems:
        raise RunError(f"hive apispec: the round-trip check found {len(verdict.problems)} "
                       "difference(s):", "round_trip", verdict.problems)
    return verdict
