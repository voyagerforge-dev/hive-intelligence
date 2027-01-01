"""The records of a job, on disk beside its ledger.

    <job>/documents/<document>/<version>/     a document record
        record.yaml   the file it cites, the converter, sections, tables and figures
        text.md       the text, with the anchors that cards cite
        rows.jsonl    every table row as fields
        ledger.jsonl  every element and its state
        blocks.jsonl  each block of text.md as the handler read it, with the element it shows
        docling.json  the DoclingDocument of the reader, with tracked changes in CriticMarkup and
                      secrets masked

    <job>/mappings/<name>/<version>/          a mapping record
    <job>/tables/<name>/<version>/            a table record
        record.yaml   the file it cites, its sheets with their headers, and counts
        rows.jsonl    every row of every sheet, with every cell
        ledger.jsonl  every element and its state

The bloat pass (`hive.ingest.bloat`) rewrites text.md, ledger.jsonl and record.yaml of a document
record, and it never changes blocks.jsonl, so every removal can be undone.

A version appears only when all its files are written. The records hold the content of the files,
so they stay inside the job directory, which only its owner can read. One job keeps one namespace
for all its records.
"""
from __future__ import annotations

import json
import shutil
import tempfile
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path

import yaml

from hive.ingest import ledger
from hive.ingest.document.tracked import CHANGES, counts

# libyaml reads and writes a few hundred record headers in a moment; the pure code does not.
_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_DUMPER = getattr(yaml, "CSafeDumper", yaml.SafeDumper)

DOCUMENTS, MAPPINGS, TABLES = "documents", "mappings", "tables"
# {the kind in a record id: the directory of its records}
KINDS = {"doc": DOCUMENTS, "mapping": MAPPINGS, "table": TABLES}
RECORD, TEXT, ROWS, LEDGER, BLOCKS, DOCLING = (
    "record.yaml", "text.md", "rows.jsonl", "ledger.jsonl", "blocks.jsonl", "docling.json")
_NAMESPACE = "namespace.json"


class Records:
    """The records of one kind of a job."""

    def __init__(self, job_directory: Path, kind: str = DOCUMENTS):
        self.job = job_directory
        self.directory = job_directory / kind

    def path(self, name: str, version: str) -> Path:
        return self.directory / name / version

    def namespace(self) -> str | None:
        """The namespace of the record ids of this job, or None before the first record."""
        for kind in KINDS.values():
            file = self.job / kind / _NAMESPACE
            if file.is_file():
                return str(json.loads(file.read_text(encoding="utf-8")))
        return None

    def hold(self, namespace: str) -> None:
        """Keep the namespace of the job before its first record."""
        self.directory.mkdir(mode=0o700, exist_ok=True)
        (self.directory / _NAMESPACE).write_text(json.dumps(namespace), encoding="utf-8")

    def update(self, version: Path, files: Mapping[str, str | Iterable[str]]) -> None:
        """Rewrite files of a record, each in one step."""
        for name, content in files.items():
            staging = version / f".{name}.writing"
            _put(staging, content)
            staging.replace(version / name)

    def all(self) -> Iterator[Path]:
        return (p.parent for p in sorted(self.directory.glob(f"[!.]*/*/{RECORD}")))

    def header(self, version: Path) -> dict:
        return yaml.load((version / RECORD).read_text(encoding="utf-8"), Loader=_LOADER)

    def elements(self, version: Path) -> list[ledger.Entry]:
        return read_lines(version / LEDGER)

    def write(self, namespace: str, name: str, version: str,
              files: Mapping[str, str | Iterable[str]]) -> Path:
        """Write one record. The content of a file may come in pieces, as a large one does."""
        self.hold(namespace)
        staging = Path(tempfile.mkdtemp(prefix=".writing-", dir=self.directory))
        try:
            for file, content in files.items():
                _put(staging / file, content)
            target = self.path(name, version)
            target.parent.mkdir(mode=0o700, exist_ok=True)
            shutil.rmtree(target, ignore_errors=True)
            staging.rename(target)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return target

    def totals(self) -> tuple[int, Counter, Counter, set[str], Counter]:
        """(records, elements by state, masked values by detector, the files they cite, tracked
        changes by sort). Each element ledger is gated."""
        count, states, files = 0, Counter(dict.fromkeys(ledger.ELEMENT_STATES, 0)), set()
        masked: Counter = Counter()
        changes = Counter(dict.fromkeys(CHANGES, 0))
        for version in self.all():
            elements = self.elements(version)
            ledger.verify_elements(elements)
            count += 1
            states.update(str(e["state"]) for e in elements)
            masked.update(str(e["detector"]) for e in elements if "detector" in e)
            files.update(self.header(version)["source"]["files"])
            changes.update(counts(elements))
        return count, states, masked, files, changes


def read_lines(path: Path) -> list[dict]:
    # Only a newline ends a line: a value may hold a line separator of its own.
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _put(file: Path, content: str | Iterable[str]) -> None:
    with file.open("w", encoding="utf-8") as handle:
        handle.writelines([content] if isinstance(content, str) else content)


def header_text(header: Mapping[str, object]) -> str:
    return yaml.dump(dict(header), Dumper=_DUMPER, sort_keys=False, allow_unicode=True,
                     width=100)


def lines(rows: Iterable[Mapping[str, object]]) -> Iterator[str]:
    return (json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
