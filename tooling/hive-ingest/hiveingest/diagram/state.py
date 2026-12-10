"""What the diagram run keeps, in the job and across jobs.

    <job>/diagrams/
        sources.jsonl         what code read in each file and document record
        transcriptions.jsonl  what Claude read from pictures
        reused.jsonl          decisions that an earlier job made about the same pictures
        pictures/             each picture as the session opens it
        ocr/                  the text that OCR read in a picture, and its table grids
        records/              the diagram records, rebuilt after each change
        ledger.jsonl          every shape and picture and its state
    <jobs>/pictures/<namespace>/<sha256>.json
                              the settled decision about one picture, for later jobs

The lines of a `.jsonl` file are only added: the last line of a key counts. A transcription
without the list of its masks was kept before masking, so it is not read, in a job or from the
register.
"""
from __future__ import annotations

import json
import shutil
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from hiveingest.jobs import JobStore

DIAGRAMS = "diagrams"
LEDGER, RECORDS, PICTURES = "ledger.jsonl", "records", "pictures"
_SOURCES, _TRANSCRIPTIONS, _REUSED, _OCR, _READINGS = (
    "sources.jsonl", "transcriptions.jsonl", "reused.jsonl", "ocr", "readings.jsonl")


def _lines(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    with path.open(encoding="ascii") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def replace_text(path: Path, text: str) -> None:
    staging = path.with_name(f".{path.name}.writing")
    staging.write_text(text, encoding="utf-8")
    staging.replace(path)


def _unmasked(transcription: Mapping[str, Any]) -> bool:
    return "masked" not in transcription


def _readable(entry: Mapping[str, Any]) -> bool:
    return "transcription" not in entry or not _unmasked(entry["transcription"])


class DiagramState:
    def __init__(self, job_directory: Path):
        self.job = job_directory
        self.directory = job_directory / DIAGRAMS

    def exists(self) -> bool:
        return self.directory.is_dir()

    def create(self) -> None:
        self.directory.mkdir(mode=0o700, exist_ok=True)

    def _add(self, name: str, line: Mapping[str, Any]) -> None:
        self.create()
        # ASCII escapes keep a file name that is not valid UTF-8 exactly as it is.
        with (self.directory / name).open("a", encoding="ascii") as handle:
            handle.write(json.dumps(line) + "\n")

    def sources(self) -> dict[str, dict[str, Any]]:
        return {str(s["key"]): s for s in _lines(self.directory / _SOURCES)}

    def add_source(self, source: Mapping[str, Any]) -> None:
        self._add(_SOURCES, source)

    def transcriptions(self) -> list[dict[str, Any]]:
        return [t for t in _lines(self.directory / _TRANSCRIPTIONS) if not _unmasked(t)]

    def unmasked(self) -> set[str]:
        """`sha256:number` of each transcription of this job that is not read."""
        return {f"{t['sha256']}:{t['number']}"
                for t in _lines(self.directory / _TRANSCRIPTIONS) if _unmasked(t)}

    def add_transcription(self, transcription: Mapping[str, Any]) -> None:
        self._add(_TRANSCRIPTIONS, transcription)

    def reused(self) -> dict[str, dict[str, Any]]:
        return {str(e["sha256"]): e for e in _lines(self.directory / _REUSED) if _readable(e)}

    def add_reused(self, entry: Mapping[str, Any]) -> None:
        self._add(_REUSED, entry)

    def readings(self) -> dict[str, dict[str, Any]]:
        """Machine-read picture records (flat raster diagrams and table reads), keyed by sha256."""
        return {str(r["sha256"]): r for r in _lines(self.directory / _READINGS) if "masked" in r}

    def add_reading(self, reading: Mapping[str, Any]) -> None:
        self._add(_READINGS, reading)

    def save_picture(self, sha256: str, data: bytes, extension: str) -> str:
        """Keep a picture. Returns its path inside the job."""
        self.create()
        directory = self.directory / PICTURES
        directory.mkdir(mode=0o700, exist_ok=True)
        target = directory / f"{sha256}.{extension}"
        if not target.is_file():
            staging = target.with_name(f".{target.name}.writing")
            staging.write_bytes(data)
            staging.replace(target)
        return target.relative_to(self.job).as_posix()

    def ocr(self, sha256: str) -> list[str] | None:
        file = self.directory / _OCR / f"{sha256}.json"
        if not file.is_file():
            return None
        raw = json.loads(file.read_text(encoding="utf-8"))
        return raw if isinstance(raw, list) else list(raw.get("texts") or [])

    def ocr_reading(self, sha256: str) -> dict[str, Any] | None:
        """Full OCR reading dict (`texts`, `tables`, optional `converter`), or None."""
        file = self.directory / _OCR / f"{sha256}.json"
        if not file.is_file():
            return None
        raw = json.loads(file.read_text(encoding="utf-8"))
        if isinstance(raw, list):
            return {"texts": list(raw), "tables": []}
        return dict(raw)

    def save_ocr(self, sha256: str, texts: Sequence[str],
                 tables: Sequence[Mapping[str, Any]],
                 converter: Mapping[str, str] | None = None) -> None:
        directory = self.directory / _OCR
        directory.mkdir(mode=0o700, exist_ok=True)
        payload: dict[str, Any] = {"texts": list(texts), "tables": [dict(t) for t in tables]}
        if converter:
            payload["converter"] = dict(converter)
        replace_text(directory / f"{sha256}.json", json.dumps(payload))

    def ledger(self) -> list[dict[str, Any]]:
        return _lines(self.directory / LEDGER)

    def write_outputs(self, records: Mapping[str, str], ledger: Sequence[Mapping[str, Any]]) -> None:
        self.create()
        staging = Path(tempfile.mkdtemp(prefix=".writing-", dir=self.directory))
        try:
            for name, content in records.items():
                (staging / name).write_text(content, encoding="utf-8")
            target = self.directory / RECORDS
            shutil.rmtree(target, ignore_errors=True)
            staging.rename(target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        replace_text(self.directory / LEDGER, "".join(json.dumps(e) + "\n" for e in ledger))


class Register:
    """The settled decision about each picture of a namespace, so that the same picture gets the
    same decision in every job of one jobs directory."""

    def __init__(self, store: JobStore, namespace: str):
        self.directory = store.directory / "pictures" / (namespace.replace("/", ".") or "_")

    def find(self, sha256: str) -> dict[str, Any] | None:
        file = self.directory / f"{sha256}.json"
        try:
            entry = json.loads(file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        return entry if _readable(entry) else None

    def keep(self, entry: Mapping[str, Any]) -> None:
        if self.find(str(entry["sha256"])) == json.loads(json.dumps(entry)):
            return
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        replace_text(self.directory / f"{entry['sha256']}.json", json.dumps(entry, indent=1))
