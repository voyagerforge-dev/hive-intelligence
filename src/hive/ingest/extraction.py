"""What every extraction does around its reader: which files it takes, the id of each record, the
bytes that it may read, what happens to a file that fails or holds a credential, and the short
replies.

Each file is read once. Those bytes are checked for a credential and compared with the ledger
before anything else reads them. A file that cannot be extracted goes to the catch-all with the
reason, and a later run tries it again.
"""
from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from hive.ingest import ledger, packages
from hive.ingest.credentials import find_credential
from hive.ingest.document.text import slug
from hive.ingest.jobs import Job, JobStore
from hive.ingest.ladder import CODE, PIN
from hive.ingest.names import shown
from hive.ingest.records import KINDS, LEDGER, RECORD, Records
from hive.ingest.registry import CLAIMED, EXCLUDED, credential_reason
from hive.ingest.selection import claimant
from hive.ingest.summary import LIST_LIMIT

_NAMESPACE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*(?:/[a-z0-9]+(?:-[a-z0-9]+)*)*")
_RECORD_ID = re.compile(rf"(?:.+/)?({'|'.join(KINDS)})/([^/@.][^/@]*)@([^/@.][^/@]*)")
_TEXT_LIMIT = 200
_PAGE_LIMIT = 100
# Two runs over one job would race for its ledger.
RUNNING = threading.Lock()


class ExtractError(ValueError):
    """The request cannot be carried out as asked. Nothing was extracted."""


class Failed(Exception):
    """This one file could not become a record."""


class Credential(Exception):
    def __init__(self, kind: str, member: str | None = None):
        super().__init__(kind)
        self.kind, self.member = kind, member


@dataclass(frozen=True)
class Identity:
    # The kind in the record id: `doc`, `mapping` or `table`.
    kind: str
    name: str
    version: str

    def record_id(self, namespace: str) -> str:
        return "/".join(p for p in (namespace, self.kind, self.name) if p)


def identities(entries: Sequence[ledger.Entry],
               kind_of: Callable[[ledger.Entry], str | None]) -> dict[str, Identity]:
    """The kind, name and version of the record of every file that can be extracted. `kind_of`
    gives the kind of record of a file, or None for a file that is not taken.

    The name comes from the version family of the file name. The version is the one the name
    states, else the content hash. Different content under one name and version is kept apart by
    that hash, so that an id never means two files.
    """
    named: dict[str, Identity] = {}
    contents: dict[Identity, set[str]] = {}
    for entry in entries:
        kind = kind_of(entry)
        if kind is None:
            continue
        digest = str(entry["sha256"])[:8]
        stated = entry["file_version"]
        identity = Identity(kind, slug(shown(entry["family"])),
                            f"v{stated}" if stated else f"sha-{digest}")
        named[str(entry["path"])] = identity
        contents.setdefault(identity, set()).add(str(entry["sha256"]))
    for entry in entries:
        path = str(entry["path"])
        if path in named and len(contents[named[path]]) > 1:
            shared = named[path]
            named[path] = Identity(shared.kind, shared.name,
                                   f"{shared.version}~{str(entry['sha256'])[:8]}")
    return named


def namespace(job_directory: Path, wanted: str | None) -> str:
    held = Records(job_directory).namespace()
    if wanted is None:
        return held or ""
    if wanted and not _NAMESPACE.fullmatch(wanted):
        raise ExtractError(
            f"namespace {wanted!r} is not an id: use lower case words, '-' and '/', "
            "such as a client or a product name")
    if held is not None and held != wanted:
        raise ExtractError(
            f"this job already holds records under the namespace {held!r}; scan again to "
            f"use {wanted!r}")
    return wanted


def chosen(job: Job, paths: Sequence[str] | None, takes: Callable[[ledger.Entry], bool],
           waits: Callable[[ledger.Entry], bool], otherwise: str) -> list[ledger.Entry]:
    """The files that `paths` name, or every file that the extraction takes."""
    if paths is None:
        return [e for e in job.entries if takes(e)]
    by_path = {shown(e["path"]): e for e in job.entries}
    found, refused = [], []
    for path in paths:
        entry = by_path.get(path)
        if entry is None:
            refused.append(f"{path}: not a file of job {job.record['job']}")
        elif takes(entry):
            found.append(entry)
        elif waits(entry):
            refused.append(f"{path}: format {entry['format']} is not extracted yet")
        elif entry["reason"]:
            refused.append(f"{path}: {entry['state']}: {shown(entry['reason'])}")
        else:
            refused.append(f"{path}: {otherwise}")
    if refused:
        raise ExtractError("; ".join(refused))
    return found


def check_credentials(data: bytes, name: str) -> None:
    """Raise `Credential` when the bytes, or a member of the package that they are, hold one."""
    try:
        inside = packages.check_bytes(data)
    except Exception as error:  # an unchecked file must not be read on
        # The type only: the message may quote the file.
        raise Failed(f"credential check failed: {type(error).__name__}") from error
    kind = inside.kind or find_credential(data, name)
    if kind:
        raise Credential(kind, inside.member)


def read_file(root: Path, entry: ledger.Entry) -> bytes:
    """The bytes of a file that is still as the scan listed it and holds no credential."""
    path = root / str(entry["path"])
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise Failed("it is now a link or leads out of the folder")
        data = path.read_bytes()
    except OSError as error:
        raise Failed(f"unreadable: {error.strerror or error}") from error
    check_credentials(data, path.name)
    if hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise Failed("the file changed since the scan: scan the folder again")
    return data


def copies(store: JobStore, job_id: str, named: Mapping[str, Identity], identity: Identity,
           takes: Callable[[ledger.Entry], bool]) -> list[ledger.Entry]:
    """The files of a record that the ledger, as it stands now, still gives to extraction."""
    return [e for e in store.load(job_id).entries
            if named.get(str(e["path"])) == identity and takes(e)]


def succeeded(entry: ledger.Entry) -> ledger.Entry:
    # The claim is its maker's again. The store puts back the actor of a claim of the ladder.
    restored = {**entry, "state": CLAIMED, "handler": claimant(entry), "reason": None,
                "decided_by": PIN if entry["pin"] else CODE}
    restored.pop("failed_handler", None)
    return restored


def secret(entry: ledger.Entry, kind: str, member: str | None) -> ledger.Entry:
    excluded = {**entry, "state": EXCLUDED, "handler": None, "candidates": [], "claims": [],
                "pin": None, "format": "credential", "evidence": [], "extension_mismatch": None,
                "reason": credential_reason(kind, member), "member": member, "decided_by": CODE}
    excluded.pop("failed_handler", None)
    return excluded


# -- replies ------------------------------------------------------------------------------------

def short(rows: Sequence[object], name: str) -> dict[str, object]:
    return {"count": len(rows), name: list(rows[:LIST_LIMIT]),
            "not_listed": max(0, len(rows) - LIST_LIMIT)}


def cut(element: ledger.Entry) -> ledger.Entry:
    text = element.get("text")
    if isinstance(text, str) and len(text) > _TEXT_LIMIT:
        return {**element, "text": f"{text[:_TEXT_LIMIT]}..."}
    return element


def in_state(count: int, first: Sequence[ledger.Entry], state: str) -> dict[str, object]:
    """The elements of one state that a run made: how many, and the first of them."""
    listed = [cut(e) for e in first[:LIST_LIMIT]]
    return {"count": count, "listed": listed, "not_listed": max(0, count - len(listed)),
            "all_of_them": f"list_elements with a document and the state {state!r}"}


def list_elements(store: JobStore, job_id: str, document: str, state: str | None = None,
                  offset: int = 0, limit: int = 20) -> dict[str, object]:
    """A page of the element ledger of one record: the left-out list, the gaps or everything."""
    if state is not None and state not in ledger.ELEMENT_STATES:
        raise ExtractError(f"state must be one of {', '.join(ledger.ELEMENT_STATES)}")
    if offset < 0 or not 0 < limit <= _PAGE_LIMIT:
        raise ExtractError(f"offset must not be negative and limit must be 1 to {_PAGE_LIMIT}")
    directory = store.load(job_id).ledger_path.parent
    named = _RECORD_ID.fullmatch(document)
    records = version = None
    if named:
        kind, name, release = named.groups()
        records = Records(directory, KINDS[kind])
        version = records.path(name, release)
    if (records is None or version is None or not (version / RECORD).is_file()
            or records.header(version)["cite"] != document):
        raise ExtractError(f"job {job_id} has no record {document!r}")
    found = [e for e in records.elements(version) if state is None or e["state"] == state]
    page = [cut(element) for element in found[offset: offset + limit]]
    return {"document": document, "state": state, "count": len(found), "offset": offset,
            "elements": page, "not_listed": max(0, len(found) - offset - len(page)),
            "ledger": shown(version / LEDGER)}
