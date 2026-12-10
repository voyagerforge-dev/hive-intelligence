"""The diagram run: read the drawings and pictures of a job and of its document records.

Each file that the diagram handler holds is read once. Its bytes are checked for a credential
and compared with the ledger first. The pictures of document records come from the records and
their source files, so a document needs its record first. What comes back to the caller is ids,
counts and short lists.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from pathlib import Path

from hiveingest import extraction, fingerprints, ledger, masking
from hiveingest import records as records_store
from hiveingest.diagram.collect import UNREADABLE, Source, read_file, read_record
from hiveingest.diagram.publish import publish
from hiveingest.diagram.resolve import (
    CONTENT_CHOICE,
    PICTURE_OPTIONS,
    TRANSCRIPT,
    _by_code,
    _gathered,
    edge_counts,
    picture_counts,
)
from hiveingest.diagram.state import LEDGER, RECORDS, DiagramState, Register
from hiveingest.extraction import Credential, Failed, Identity
from hiveingest.handlers.diagram import DiagramHandler
from hiveingest.jobs import Job, JobStore
from hiveingest.ladder import PICTURE, Decision, last_number
from hiveingest.names import shown
from hiveingest.records import Records
from hiveingest.reference import ReferenceIndex, authority_rank, load_reference
from hiveingest.selection import claimant, extractable, taken

# Formats of a document whose record may hold pictures.
_ILLUSTRATED = frozenset({"docx", "pptx", "pdf", "html", "markdown"})
_PAGE_LIMIT = 100
_FAILURES: tuple[type[Exception], ...] = (Failed, *UNREADABLE)


class DiagramError(ValueError):
    """The request cannot be carried out as asked."""


def _drawn(entry: ledger.Entry) -> bool:
    return taken(entry) and claimant(entry) == DiagramHandler.name


def _groups(entries: Sequence[ledger.Entry], accepted,
            kind: str) -> dict[Identity, list[ledger.Entry]]:
    """The files of each content: what is read once. `kind` is that of their record ids."""
    named = extraction.identities(entries, lambda e: kind if accepted(e) else None)
    groups: dict[Identity, list[ledger.Entry]] = {}
    for entry in entries:
        identity = named.get(str(entry["path"]))
        if identity:
            groups.setdefault(identity, []).append(entry)
    return groups


def _chosen(job: Job, paths: Sequence[str] | None) -> set[str] | None:
    if paths is None:
        return None
    by_path = {shown(e["path"]): e for e in job.entries}
    refused = [f"{p}: not a file of job {job.record['job']}" if p not in by_path
               else f"{p}: neither the diagram nor the document handler reads it"
               for p in paths
               if p not in by_path or not (_drawn(by_path[p]) or extractable(by_path[p]))]
    if refused:
        raise DiagramError("; ".join(refused))
    return {str(by_path[p]["path"]) for p in paths}


class _Run:
    def __init__(self, store: JobStore, job: Job, namespace: str,
                 reference: ReferenceIndex | None = None):
        self.store, self.namespace = store, namespace
        self.reference = reference
        self.job_id = str(job.record["job"])
        self.root = Path(str(job.record["root"]))
        self.state = DiagramState(job.ledger_path.parent)
        self.records = Records(job.ledger_path.parent)
        self.known = self.state.sources()
        self.read = self.already = self.reused_from_reference = 0
        self.failed: list[dict[str, str]] = []
        self.secrets: list[dict[str, str]] = []

    def _keep(self, source: Source, **more: object) -> None:
        with self.store.locked(self.job_id):
            self.state.add_source({**source.kept(), **more})

    def _done(self, key: str, sha256: object) -> bool:
        held = self.known.get(key)
        return bool(held and held["sha256"] == sha256 and not held.get("failed"))

    def _excluded(self, entry: ledger.Entry, found: Credential) -> None:
        self.store.replace(self.job_id, {
            str(entry["path"]): extraction.secret(entry, found.kind, found.member)})
        self.secrets.append({"path": shown(entry["path"]), "kind": found.kind,
                             **({"member": shown(found.member)} if found.member else {})})

    def drawing(self, identity: Identity, files: list[ledger.Entry]) -> None:
        """One file of the diagram handler, with every copy of it."""
        first = files[0]
        key = f"file:{identity.name}@{identity.version}"
        if self._done(key, first["sha256"]):
            self.already += len(files)
            return
        fmt = str(first["format"])
        source = Source(self.state, key, [str(e["path"]) for e in files], str(first["sha256"]),
                        self.namespace)
        try:
            data = extraction.read_file(self.root, first)
            read_file(source, identity.name, identity.version, fmt, data)
        except Credential as found:
            self._excluded(first, found)
            return
        except _FAILURES as error:
            said = str(error) if isinstance(error, Failed) else f"{type(error).__name__}: {error}"
            reason = masking.message(shown(said))[:300]
            self.failed += [{"path": shown(e["path"]), "reason": reason} for e in files]
            if fmt == "pptx":
                # Its text is the document handler's: only the drawing is a gap.
                source = Source(self.state, key, source.paths, str(first["sha256"]),
                                self.namespace)
                source.gap("file", f"the slides cannot be read as diagrams: {reason}")
                self._keep(source, failed=True)
            else:
                self.store.replace(self.job_id, {
                    str(e["path"]): ledger.failed_entry(e, claimant(e), reason) for e in files})
            return
        self._keep(source)
        self.read += len(files)
        if fmt != "pptx":
            self.store.replace(self.job_id, {str(e["path"]): extraction.succeeded(e)
                                             for e in files if e.get("failed_handler")})

    def record(self, identity: Identity, files: list[ledger.Entry]) -> bool:
        """The pictures of one document record. Returns False when there is no record yet."""
        version = self.records.path(identity.name, identity.version)
        if not (version / records_store.RECORD).is_file():
            return False
        first = files[0]
        cite = f"{identity.record_id(self.namespace)}@{identity.version}"
        key = f"record:{cite}"
        if self._done(key, first["sha256"]):
            return True
        header = self.records.header(version)
        source = Source(self.state, key, header["source"]["files"], str(first["sha256"]),
                        self.namespace)
        try:
            data = extraction.read_file(self.root, first)
            read_record(source, self.records, version, identity.name,
                        str(first["format"]), data)
        except Credential as found:
            self._excluded(first, found)
        except _FAILURES as error:
            reason = masking.message(shown(f"{type(error).__name__}: {error}"))[:300]
            self.failed.append({"path": shown(first["path"]), "reason": reason})
            source = Source(self.state, key, source.paths, str(first["sha256"]), self.namespace)
            source.gap("pictures", f"the pictures of the document cannot be collected: {reason}")
            self._keep(source, failed=True)
        else:
            self._keep(source)
        return True

    def reuse(self) -> None:
        """Take the decisions that earlier jobs made about pictures that are new to this one,
        from the machine-local register and, when given, the published corpus reference."""
        register = Register(self.store, self.namespace)
        held = self.state.reused()
        job = self.store.load(self.job_id)
        decided = {d.ref for d in job.decisions}
        transcribed = {t["sha256"] for t in self.state.transcriptions()}
        number = last_number(job.decisions)

        if self.reference is None:
            for source in self.state.sources().values():
                for picture in source["pictures"]:
                    sha256 = picture["sha256"]
                    if sha256 in held or sha256 in decided or sha256 in transcribed:
                        continue
                    earlier = register.find(sha256)
                    if earlier and earlier["job"] != self.job_id:
                        self.state.add_reused(earlier)
                        held[sha256] = earlier
            return

        pictures = _gathered(self.state.sources())
        for sha256, picture in pictures.items():
            if sha256 in held or sha256 in decided or sha256 in transcribed:
                continue
            earlier = register.find(sha256)
            if earlier and earlier["job"] == self.job_id:
                earlier = None
            if picture.secret:
                if earlier:
                    self.state.add_reused(earlier)
                    held[sha256] = earlier
                continue
            fps = fingerprints.picture_fingerprints(sha256, picture.dhash)
            exact_entry = self.reference.exact_winner(PICTURE, fps)
            if exact_entry is not None and exact_entry.cancelled:
                # A published cancellation suppresses any lower-or-equal-authority local cache.
                if earlier and authority_rank(str(earlier.get("actor", ""))) > exact_entry.authority_rank:
                    self.state.add_reused(earlier)
                    held[sha256] = earlier
                continue
            match = self.reference.lookup(PICTURE, fps, allowed_choices=set(PICTURE_OPTIONS))
            if match is not None:
                local_rank = authority_rank(str(earlier.get("actor", ""))) if earlier else 0
                use_local = bool(
                    earlier and (
                        local_rank > match.entry.authority_rank
                        or (
                            earlier.get("outcome") == TRANSCRIPT
                            and match.entry.choice == CONTENT_CHOICE
                            and local_rank >= match.entry.authority_rank
                        )
                    )
                )
                if use_local and earlier is not None:
                    self.state.add_reused(earlier)
                    held[sha256] = earlier
                    continue
                if _by_code(picture):
                    continue
                number += 1
                decision = Decision.new(
                    f"d-{number:04d}", PICTURE, picture.paths, PICTURE_OPTIONS)
                decision.ref = sha256
                decision.about = f"is the picture {picture.id} decoration or content"
                decision.view = (
                    str(self.store.directory / self.job_id / picture.view)
                    if picture.view
                    else ""
                )
                decision.fingerprints = fps
                assert match.entry.choice is not None
                decision.settle_from_reference(
                    choice=match.entry.choice,
                    original_actor=match.entry.actor,
                    source_job_id=match.entry.source_job_id,
                    source_decision_id=match.entry.source_decision_id,
                    match_kind=match.match_kind,
                    model=match.entry.model,
                    confidence=match.entry.confidence,
                    distance=match.distance,
                    recorded_at=match.entry.recorded_at,
                )
                self.store.save_decision(self.job_id, decision)
                decided.add(sha256)
                self.reused_from_reference += 1
                continue
            if earlier:
                self.state.add_reused(earlier)
                held[sha256] = earlier


def _in_state(elements: Sequence[Mapping[str, object]], state: str) -> dict[str, object]:
    found = [{k: v for k, v in e.items() if k != "text"} for e in elements if e["state"] == state]
    return {**extraction.short(found, "listed"),
            "all_of_them": f"list_diagram_elements with the state {state!r}"}


def extract_diagrams(store: JobStore, job_id: str, namespace: str | None = None,
                     paths: Sequence[str] | None = None, *,
                     reference: str | Path | ReferenceIndex | None = None) -> dict[str, object]:
    """Read the drawings and pictures of a job that are not read yet, and summarise them."""
    ref_index = load_reference(reference)
    with extraction.RUNNING:
        job = store.load(job_id)
        records = Records(job.ledger_path.parent)
        namespace = extraction.namespace(job.ledger_path.parent, namespace)
        chosen = _chosen(job, paths)

        def wanted(files: list[ledger.Entry]) -> bool:
            return chosen is None or any(str(e["path"]) in chosen for e in files)

        records.hold(namespace)
        run = _Run(store, job, namespace, reference=ref_index)
        run.state.create()
        for identity, files in _groups(job.entries, _drawn, "diagram").items():
            if wanted(files):
                run.drawing(identity, files)
        waiting: list[dict[str, str]] = []
        for identity, files in _groups(store.load(job_id).entries, extractable, "doc").items():
            if wanted(files) and not run.record(identity, files):
                waiting += [{"path": shown(e["path"])} for e in files
                            if e["format"] in _ILLUSTRATED]
        with store.locked(job_id):
            run.reuse()
            resolved = publish(store, job_id)
        assert resolved is not None
        elements = resolved.ledger
        states = Counter(str(e["state"]) for e in elements)
        rows = [{"path": shown(d["path"]),
                 "record": d["record"] and d["record"]["cite"],
                 "nodes": len(d["record"]["nodes"]) if d["record"] else 0,
                 "edges": len(d["record"]["edges"]) if d["record"] else 0}
                for d in resolved.drawings]
        return {
            "job": job_id,
            "left_out": _in_state(elements, ledger.LEFT_OUT),
            "gaps": _in_state(elements, ledger.GAP),
            "namespace": namespace, "read": run.read,
            "already_read": run.already,
            "failed": extraction.short(run.failed, "files"),
            "credentials": extraction.short(run.secrets, "files"),
            "elements": {state: states[state] for state in ledger.ELEMENT_STATES},
            "drawings": extraction.short(rows, "listed"),
            "edges": edge_counts(resolved.records),
            "pictures": picture_counts(resolved),
            **({"reused_from_reference": run.reused_from_reference}
               if ref_index is not None else {}),
            "documents_waiting": {**extraction.short(waiting, "files"),
                                  "next": "extract_documents, then extract_diagrams again"},
            "records": shown(run.state.directory / RECORDS),
        }


def list_diagram_elements(store: JobStore, job_id: str, state: str | None = None,
                          offset: int = 0, limit: int = 20) -> dict[str, object]:
    """A page of the diagram ledger: every shape and picture and its state."""
    if state is not None and state not in ledger.ELEMENT_STATES:
        raise DiagramError(f"state must be one of {', '.join(ledger.ELEMENT_STATES)}")
    if offset < 0 or not 0 < limit <= _PAGE_LIMIT:
        raise DiagramError(f"offset must not be negative and limit must be 1 to {_PAGE_LIMIT}")
    held = DiagramState(store.load(job_id).ledger_path.parent)
    if not held.exists():
        raise DiagramError(f"job {job_id} has had no extract_diagrams run")
    found = [e for e in held.ledger() if state is None or e["state"] == state]
    page = [extraction.cut(element) for element in found[offset: offset + limit]]
    return {"job": job_id, "state": state, "count": len(found), "offset": offset,
            "elements": page, "not_listed": max(0, len(found) - offset - len(page)),
            "ledger": shown(held.directory / LEDGER)}
