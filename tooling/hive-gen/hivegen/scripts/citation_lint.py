"""Lint the record ids that cards cite in `sources:`. Errors (exit 1): a cited id that does not
resolve in the context of its card, such as a made-up id or a version that the record does not
have. A cited element that a newer version of its record changed is flagged SOURCE CHANGED, and a
concept card citing more than 8 substantive document records is flagged WARNING, for a person to
review: neither flag fails the run. No model is called.
Usage: hivegen-citation-lint <concepts_dir> [--clients DIR] [--records DIR]"""
import argparse
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from hivegen.corpus import require_dir
from hivegen.records import (
    DOC,
    KINDS,
    MIN_SUBSTANTIVE_DOC_BYTES,
    RECORD,
    Library,
    RecordError,
    RecordId,
    Unresolved,
    doc_body_bytes,
    ids_in,
    parse_id,
    record_roots,
    require_shared_records,
)

DEFAULT_MAX_SUBSTANTIVE_DOCS_WARN = 8

_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_FRONT_MATTER = re.compile(
    r"\A﻿?---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE | re.DOTALL)
# A record id whose version is left off: `acme/doc/design`, `acme/doc/design#t1.r1`.
_NO_VERSION = re.compile(
    r"(?P<record>(?:[^/@#\s]+/)*(?P<kind>doc|mapping|table|diagram)/(?P<name>[^/@#\s]+))"
    r"(?P<anchor>#\S*)?")


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    cards: int = 0
    citing: int = 0
    citations: int = 0


def _cards(concepts: Path, clients: Path | None) -> Iterator[tuple[str, str | None, Path]]:
    """(card id, client or None, file) of every card. The files of records are not cards."""
    trees: list[tuple[str, str | None, Path]] = [("", None, concepts)]
    if clients is not None:
        trees += [(f"clients/{folder.name}/", folder.name, folder)
                  for folder in sorted(clients.iterdir())
                  if folder.is_dir() and not folder.name.startswith(".")]
    for prefix, client, tree in trees:
        for path in sorted(tree.rglob("*.md")):
            relative = path.relative_to(tree)
            if path.name in ("index.md", "log.md") or (path.parent / RECORD).is_file():
                continue
            if client is not None and relative.parts[0] in KINDS.values():
                continue
            kind = "" if client is not None else f"{concepts.name}/"
            yield f"{kind}{prefix}{relative.with_suffix('').as_posix()}", client, path


def _front_and_references(path: Path) -> tuple[dict[str, object], list[str]]:
    """(front matter dict, refs of `sources:`) of a card. Raises ValueError if unreadable."""
    try:
        found = _FRONT_MATTER.match(path.read_text(encoding="utf-8"))
        front = yaml.load(found[1], Loader=_LOADER) if found else None
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as error:
        raise ValueError(f"front matter cannot be read: {type(error).__name__}") from error
    front_map = front if isinstance(front, dict) else {}
    sources = front_map.get("sources")
    items = sources if isinstance(sources, list) else [sources]
    refs = (item.get("ref") if isinstance(item, dict) else item for item in items)
    return front_map, [ref.strip() for ref in refs if isinstance(ref, str)]


def _references(path: Path) -> list[str]:
    """The refs of the `sources:` of a card. Raises ValueError when the card cannot be read."""
    return _front_and_references(path)[1]


def _is_concept_card(front: dict[str, object], client: str | None) -> bool:
    raw_type = front.get("type")
    if isinstance(raw_type, str) and raw_type.strip():
        return raw_type.strip().casefold() == "concept"
    return client is None


def _count_substantive_docs(
    library: Library,
    refs: list[str],
    *,
    min_substantive_bytes: int = MIN_SUBSTANTIVE_DOC_BYTES,
) -> tuple[int, int]:
    """Return `(substantive_docs, stub_docs)` across unique cited document records.

    Document records whose frontmatter-stripped body is strictly under `min_substantive_bytes`
    are ignored as stubs when record text is accessible; when a record cannot be resolved on disk,
    fall back to counting the unique cited document record as substantive.
    """
    by_record: dict[str, list[RecordId]] = {}
    for ref in refs:
        record_id = parse_id(ref)
        if record_id is not None and record_id.kind == DOC:
            by_record.setdefault(record_id.record, []).append(record_id)
    substantive = 0
    stubs = 0
    for record_ids in by_record.values():
        sizes: list[int] = []
        unresolved = False
        for record_id in record_ids:
            try:
                version = library.find(record_id)
                sizes.append(doc_body_bytes(version))
            except (Unresolved, RecordError, OSError):
                unresolved = True
        if unresolved or (sizes and max(sizes) >= min_substantive_bytes):
            substantive += 1
        else:
            stubs += 1
    return substantive, stubs


def _unversioned(library: Library, ref: str) -> bool:
    """Whether a ref reads like a record id that leaves the version off."""
    found = None if "://" in ref else _NO_VERSION.fullmatch(ref)
    if found is None:
        return False
    # Without an element, only the name of a record that exists tells it from a file path.
    return found["anchor"] is not None or bool(library.versions(
        RecordId(found["record"], found["kind"], found["name"], "")))


def _check(library: Library, card: str, ref: str, report: Report) -> bool:
    """Check one ref of a card. Returns whether it cites a record."""
    record_id = parse_id(ref)
    try:
        if record_id is None:
            if ids_in(ref):
                report.errors.append(f"{card}: {ref}: it holds a record id beside other text: "
                                     "a ref that cites a record is its id alone")
            elif _unversioned(library, ref):
                report.errors.append(f"{card}: {ref}: it names no version: cite "
                                     "<record>@<version>")
            else:
                return False
        else:
            changed = library.change(record_id)
            if changed:
                report.changed.append(f"{card}: {ref}: {changed}")
    except (Unresolved, RecordError) as error:
        report.errors.append(f"{card}: {ref}: {error}")
    return True


def lint(
    concepts_dir: Path,
    clients_dir: Path | None = None,
    records_dir: Path | None = None,
    *,
    max_substantive_docs: int = DEFAULT_MAX_SUBSTANTIVE_DOCS_WARN,
    min_substantive_bytes: int = MIN_SUBSTANTIVE_DOC_BYTES,
) -> Report:
    report = Report()
    libraries: dict[str | None, Library] = {}
    concepts = Path(concepts_dir).resolve()
    clients = None if clients_dir is None else Path(clients_dir).resolve()
    for card, client, path in _cards(concepts, clients):
        report.cards += 1
        try:
            front, refs = _front_and_references(path)
        except ValueError as error:
            report.errors.append(f"{card}: {error}")
            continue
        if not refs:
            continue
        if client not in libraries:
            # A card cites what its own context sees: shared records, and those of its client.
            libraries[client] = Library(record_roots(records_dir, clients, client))
        library = libraries[client]
        cited = sum([_check(library, card, ref, report) for ref in refs])
        report.citations += cited
        report.citing += bool(cited)
        if _is_concept_card(front, client):
            substantive, stubs = _count_substantive_docs(
                library, refs, min_substantive_bytes=min_substantive_bytes,
            )
            if substantive > max_substantive_docs:
                stub_note = (
                    f"; ignored {stubs} stub(s) < {min_substantive_bytes} bytes"
                    if stubs else ""
                )
                report.warnings.append(
                    f"{card}: cites {substantive} substantive source documents "
                    f"(limit {max_substantive_docs}{stub_note}): "
                    "consider splitting into a hub and child sub-concept cards"
                )
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="hivegen-citation-lint",
        description="Resolve every record id that cards cite, flag changed sources, "
                    "and warn on high source-document fan-in.")
    ap.add_argument("concepts_dir", help="the corpus concepts/ tree")
    ap.add_argument("--clients", metavar="DIR",
                    help="the corpus clients/ tree: its cards, and the records of each client")
    ap.add_argument("--records", metavar="DIR",
                    help="the folder of shared records, one folder for each product")
    args = ap.parse_args(argv)
    concepts = require_dir(args.concepts_dir, setting="concepts_dir", what="the cards to lint")
    clients = None if args.clients is None else require_dir(
        args.clients, setting="--clients", what="the client cards and records")
    records = None if args.records is None else require_dir(
        args.records, setting="--records", what="the shared records")
    try:
        require_shared_records(records, "--records")
    except ValueError as error:
        raise SystemExit(str(error)) from None
    report = lint(concepts, clients, records)
    if not report.cards:
        report.errors.append(f"{concepts}: there is no card to lint")
    for line in report.changed:
        print(f"SOURCE CHANGED {line}")
    for line in report.warnings:
        print(f"WARNING {line}")
    for line in report.errors:
        print(f"ERROR {line}")
    print(f"citation_lint: {report.cards} cards, {report.citations} record citations in "
          f"{report.citing} cards: {len(report.errors)} errors, "
          f"{len(report.changed)} source changed, {len(report.warnings)} warnings")
    return 1 if report.errors else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
