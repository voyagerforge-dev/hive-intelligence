"""`scan_folder`: walk every file, say what each one is, and account for all of them."""
from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from hiveingest import ledger, masking, packages
from hiveingest.credentials import credential_in
from hiveingest.dedup import DEFAULT_THRESHOLD, scan_near_duplicates
from hiveingest.detect import Detection, detect, extension_mismatch
from hiveingest.family import version_family
from hiveingest.handlers import default_registry
from hiveingest.handlers.base import FileContext
from hiveingest.jobs import JobStore
from hiveingest.ladder import CODE, PIN
from hiveingest.pins import ROUTING_FILE, Pin, RoutingError, load_routing, matching_pin
from hiveingest.registry import (
    AMBIGUOUS,
    CLAIMED,
    EXCLUDED,
    UNHANDLED,
    Registry,
    Route,
    credential_reason,
    unhandled,
)
from hiveingest.summary import LIST_LIMIT, summarise


class ScanError(ValueError):
    """The folder cannot be scanned completely, so it is not scanned at all."""


def walk(root: Path) -> Iterator[tuple[str, os.stat_result]]:
    """Every entry under `root` that is not a real directory: files, links and special files.

    Nothing is filtered. A link is reported as itself and never followed. A directory that
    cannot be listed stops the walk, because the files inside it cannot be counted.
    """
    pending = [""]
    while pending:
        relative = pending.pop()
        try:
            with os.scandir(root / relative) as listing:
                children = list(listing)
            for child in children:
                name = f"{relative}/{child.name}" if relative else child.name
                info = child.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    pending.append(name)
                else:
                    yield name, info
        except OSError as error:
            raise ScanError(
                f"cannot list directory {relative or '.'} under {root}: {error}") from error


def _seen(info: os.stat_result) -> tuple[int, int, int]:
    """Enough of a directory entry to see that it changed."""
    return info.st_size, info.st_mtime_ns, info.st_mode


def _folder(path: str | os.PathLike[str]) -> Path:
    # `Path("")` is the working directory, so an unset path has to be refused before pathlib.
    if not str(path).strip():
        raise ScanError("the folder path is empty: name the ingest folder to scan")
    root = Path(path).expanduser()
    if not root.exists():
        raise ScanError(f"folder path {root} does not exist")
    if not root.is_dir():
        raise ScanError(f"folder path {root} is not a directory")
    return root.resolve()


def _routing_entries(root: Path, source: Path | None) -> frozenset[str]:
    """The entries of the folder that are job configuration, not source content."""
    entries = {ROUTING_FILE}
    if source is not None:
        for path in (source.parent.resolve() / source.name, source.resolve()):
            if path.is_relative_to(root):
                entries.add(path.relative_to(root).as_posix())
    return frozenset(entries)


def _digest(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _entry(root: Path, relative: str, info: os.stat_result, registry: Registry,
           routing: frozenset[str], source: Path | None, pins: tuple[Pin, ...],
           used: set[Pin]) -> ledger.Entry:
    path = root / relative
    digest: str | None = None
    blocked: str | None = None
    detection = Detection("unread", ())
    if stat.S_ISLNK(info.st_mode):
        detection = Detection("symlink", ("symbolic link",))
        blocked = f"symbolic link to {os.readlink(path)!r}: not followed"
    elif not stat.S_ISREG(info.st_mode):
        detection = Detection("special", (stat.filemode(info.st_mode),))
        blocked = "not a regular file"
    else:
        try:
            digest = _digest(path)
        except OSError as error:
            blocked = f"unreadable: {error.strerror or error}"
    credential: str | None = None
    inside = packages.Inside(None, None, 0)
    if blocked is None and relative not in routing:
        # Before the format is named and before a handler sees the file.
        try:
            # The members first: an archive may store one as it is, and the whole file would
            # then match without the name of the member.
            inside = packages.check_file(path)
            credential = inside.kind or credential_in(path)
        except Exception as error:  # noqa: BLE001 - an unchecked file must reach no handler
            # The type only: the message may quote the file.
            blocked = f"credential check failed: {type(error).__name__}"
    if credential is not None:
        detection = Detection("credential", ())
    elif blocked is None:
        try:
            detection = detect(path)
        except Exception as error:  # noqa: BLE001 - a crash must leave the file listed
            detection = Detection(
                "unread", (), f"format detection failed: {type(error).__name__}: {error}"[:300])

    pin: Pin | None = None
    if relative in routing:
        route = Route(EXCLUDED, None, reason="hive-ingest routing file")
    elif credential is not None:
        route = Route(EXCLUDED, None, reason=credential_reason(credential, inside.member))
    elif blocked is not None:
        route = unhandled(blocked)
    else:
        pin, matched = matching_pin(pins, relative, digest)
        used.update(matched)
        context = FileContext(path, relative, info.st_size, str(digest), detection)
        route = registry.route(context, pinned=pin.handler if pin else None)

    reason = route.reason
    if route.state == UNHANDLED and reason:
        reason = masking.message(reason)  # it may quote the error of a parser, and so the file

    name = relative.rsplit("/", 1)[-1]
    family, file_version = version_family(name)
    mismatch = None
    if blocked is None and credential is None and detection.defect is None:
        mismatch = extension_mismatch(name, detection.format)
    # A claim that a pin made is the pin's. Every other settled state is code's.
    if route.state == AMBIGUOUS:
        actor = None
    else:
        actor = PIN if pin and route.state == CLAIMED else CODE
    return {
        "path": relative,
        "size": info.st_size,
        "sha256": digest,
        "format": detection.format,
        "evidence": list(detection.evidence),
        "extension_mismatch": mismatch,
        "family": family,
        "file_version": file_version,
        "state": route.state,
        "handler": route.handler,
        "candidates": list(route.candidates),
        "claims": [asdict(c) for c in route.claims],
        "pin": {**pin.record(), "source": str(source)} if pin else None,
        "reason": reason,
        "member": inside.member,
        "members_checked": inside.checked,
        "decided_by": actor,
        "decision": None,
    }


def scan_folder(path: str | os.PathLike[str], store: JobStore,
                routing_file: str | os.PathLike[str] | None = None,
                registry: Registry | None = None,
                *,
                near_duplicate_threshold: float = DEFAULT_THRESHOLD) -> dict[str, object]:
    """Scan an ingest folder into a new job and return its summary."""
    root = _folder(path)
    if store.directory == root or root in store.directory.parents:
        raise ScanError(f"the job store {store.directory} is inside the ingest folder {root}")
    if not (0.0 < near_duplicate_threshold <= 1.0):
        raise ScanError(
            f"near_duplicate_threshold must be in (0, 1], got {near_duplicate_threshold}"
        )
    registry = registry or default_registry()

    source: Path | None = None
    if routing_file is not None:
        source = Path(routing_file).expanduser().absolute()
        if not str(routing_file).strip() or not source.is_file():
            raise RoutingError(f"job routing file {str(routing_file)!r} is not a file")
    elif os.path.lexists(root / ROUTING_FILE):
        source = root / ROUTING_FILE
    pins = load_routing(source, registry.names) if source else ()

    routing = _routing_entries(root, source)
    before = dict(walk(root))
    used: set[Pin] = set()
    entries = [
        _entry(root, relative, before[relative], registry, routing, source, pins, used)
        for relative in sorted(before)
    ]
    # The count the ledger must reach is taken from the folder again, not from the ledger.
    after = dict(walk(root))
    listed = {str(e["path"]) for e in entries}
    problems = [f"{p}: in the folder, missing from the ledger" for p in sorted(set(after) - listed)]
    problems += [f"{p}: in the ledger, gone from the folder" for p in sorted(listed - set(after))]
    problems += [f"{p}: changed during the scan" for p in sorted(set(before) & set(after))
                 if _seen(before[p]) != _seen(after[p])]
    if problems:
        raise ledger.LedgerGateError(ledger.gate_message(problems))
    ledger.verify(entries, len(after))
    near_duplicates = scan_near_duplicates(
        root, entries, threshold=near_duplicate_threshold, keep=LIST_LIMIT
    )

    job = store.save(
        {
            "root": str(root),
            "created": datetime.now(UTC).isoformat(timespec="seconds"),
            "folder_files": len(after),
            "routing_file": str(source) if source else None,
            "unused_pins": [p.record() for p in pins if p not in used],
            "near_duplicates": near_duplicates,
        },
        entries,
    )
    return summarise(job)
