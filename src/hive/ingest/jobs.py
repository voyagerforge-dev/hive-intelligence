"""The job store: one directory for each scan, holding its record and its ledger.

A job appears under its id only when both files are written, so a run that stopped leaves
nothing a later step could mistake for a result.

The ladder adds `decisions.jsonl`, one line for each saved state of a decision, and the last line
of a decision counts. Each item that waits for a person has a draft card under `queue/`.
`ledger.jsonl` is rewritten with the verdicts, so it names the actor of each decided file. An
extraction rewrites it too, with what it found.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from hive.ingest import ladder
from hive.ingest.drafts import draft_card
from hive.ingest.ledger import Entry

_JOB_ID = re.compile(r"\d{8}T\d{6}Z-[0-9a-f]{8}")
_RECORD, _LEDGER = "job.json", "ledger.jsonl"
_DECISIONS, _QUEUE, _LOCK = "decisions.jsonl", "queue", ".lock"


class JobError(ValueError):
    """No such job, or no job store."""


if sys.platform == "win32":
    import msvcrt

    def _lock(handle: IO[str]) -> None:
        msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
else:
    import fcntl

    def _lock(handle: IO[str]) -> None:
        fcntl.flock(handle, fcntl.LOCK_EX)


def _lines(entries: Sequence[Entry]) -> str:
    # ASCII escapes keep a file name that is not valid UTF-8 exactly as it is.
    return "".join(json.dumps(entry) + "\n" for entry in entries)


def _replace(path: Path, text: str) -> None:
    staging = path.with_name(f".{path.name}.writing")
    staging.write_text(text, encoding="ascii")
    staging.replace(path)


@dataclass(frozen=True)
class Job:
    record: dict[str, object]
    entries: list[Entry]
    ledger_path: Path
    decisions: list[ladder.Decision]

    def draft_path(self, decision_id: str) -> Path:
        return self.ledger_path.parent / _QUEUE / f"{decision_id}.md"


def _decisions(path: Path) -> list[ladder.Decision]:
    if not path.exists():
        return []
    latest: dict[str, ladder.Decision] = {}
    with path.open(encoding="ascii") as handle:
        for line in handle:
            if line.strip():
                decision = ladder.Decision(**json.loads(line))
                latest[decision.id] = decision
    return list(latest.values())


class JobStore:
    def __init__(self, directory: str | os.PathLike[str]):
        if not str(directory).strip():
            raise JobError("--jobs-dir is empty: name the directory that holds ingest jobs")
        self.directory = Path(directory).expanduser().resolve()

    def job_ids(self) -> list[str]:
        if not self.directory.is_dir():
            return []
        return sorted(p.name for p in self.directory.iterdir() if _JOB_ID.fullmatch(p.name))

    def save(self, record: dict[str, object], entries: Sequence[Entry]) -> Job:
        # Ledgers name the files of a folder that may belong to a client: owner access only.
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        staging = Path(tempfile.mkdtemp(prefix=".writing-", dir=self.directory))
        try:
            job_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(4)}"
            record = {"job": job_id, **record}
            (staging / _LEDGER).write_text(_lines(entries), encoding="ascii")
            (staging / _RECORD).write_text(json.dumps(record, indent=2) + "\n", encoding="ascii")
            staging.rename(self.directory / job_id)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return self.load(job_id)

    def replace(self, job_id: str, changed: Mapping[str, Entry]) -> None:
        """Rewrite the ledger of a job with new entries for the paths of `changed`."""
        with self.locked(job_id):
            job = self.load(job_id)
            entries = [changed.get(str(e["path"]), e) for e in job.entries]
            ladder.apply(entries, job.decisions)
            _replace(job.ledger_path, _lines(entries))

    def _job_directory(self, job_id: str) -> Path:
        directory = self.directory / job_id
        if not _JOB_ID.fullmatch(job_id) or not directory.is_dir():
            raise JobError(f"no job {job_id!r} in {self.directory}")
        return directory

    def load(self, job_id: str) -> Job:
        directory = self._job_directory(job_id)
        try:
            record = json.loads((directory / _RECORD).read_text(encoding="ascii"))
            with (directory / _LEDGER).open(encoding="ascii") as handle:
                entries = [json.loads(line) for line in handle if line.strip()]
            decisions = _decisions(directory / _DECISIONS)
        except (OSError, ValueError, TypeError, KeyError) as error:
            raise JobError(f"job {job_id} cannot be read: {error}") from error
        ladder.apply(entries, decisions)
        return Job(record, entries, directory / _LEDGER, decisions)

    @contextmanager
    def locked(self, job_id: str) -> Iterator[None]:
        """One writer of a job at a time, across processes."""
        with (self._job_directory(job_id) / _LOCK).open("a+", encoding="ascii") as handle:
            _lock(handle)
            yield

    def save_decision(self, job_id: str, decision: ladder.Decision) -> None:
        """Keep the state of a decision, with its draft card only while a person must answer it."""
        directory = self._job_directory(job_id)
        draft = directory / _QUEUE / f"{decision.id}.md"
        waiting = decision.status == ladder.WAITING_PERSON
        if waiting:
            draft.parent.mkdir(exist_ok=True)
            draft.write_text(draft_card(job_id, decision), encoding="utf-8")
        with (directory / _DECISIONS).open("a", encoding="ascii") as handle:
            handle.write(json.dumps(decision.record()) + "\n")
        if not waiting:
            draft.unlink(missing_ok=True)

    def publish(self, job_id: str) -> None:
        """Write the standing verdicts into the ledger file."""
        job = self.load(job_id)
        _replace(job.ledger_path, _lines(job.entries))
