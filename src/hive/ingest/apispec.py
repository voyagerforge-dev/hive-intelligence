"""`run_apispec`: hand the files that the api handler claimed in a job to hive-apispec."""
from __future__ import annotations

import hashlib
import os
from collections.abc import Sequence
from pathlib import Path

from hive.apispec.run import RunError
from hive.core.corpus import CONCEPTS
from hive.core.store import SETTING, output_folder
from hive.ingest import ledger, masking
from hive.ingest.handlers.api import ApiHandler
from hive.ingest.jobs import JobStore
from hive.ingest.names import shown
from hive.ingest.registry import AMBIGUOUS, CLAIMED


class ApiSpecError(ValueError):
    """The job cannot be handed over as it was scanned."""


def _listed(entries: Sequence[ledger.Entry]) -> str:
    names = ", ".join(shown(e["path"]) for e in entries[:10])
    return names + (f" and {len(entries) - 10} more" if len(entries) > 10 else "")


def _record_failures(store: JobStore, job_id: str, handler: str,
                     claimed: Sequence[ledger.Entry], error: RunError) -> None:
    """Give each claimed file that the run failed on to the catch-all, with the reason."""
    failed = error.by_file(str(e["path"]) for e in claimed)
    store.replace(job_id, {
        str(e["path"]): ledger.failed_entry(
            e, handler, f"{len(problems)} problem(s), first: {problems[0]}")
        for e in claimed if (problems := failed.get(str(e["path"])))})


def _unchanged(root: Path, entry: ledger.Entry) -> bool:
    path = root / str(entry["path"])
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest() == entry["sha256"]


def run_apispec(store: JobStore, job_id: str, out: str | os.PathLike[str] | None, product: str,
                id_prefix: str | None = None,
                plugin: str | os.PathLike[str] | None = None) -> dict[str, object]:
    """Build the API records of a job into `<out>/db` and return the counts.

    The files are the ones the ledger gives to the api handler. A file that changed since the
    scan is refused, because the ledger would then describe another file. A file that the run
    fails on becomes unhandled in the ledger, and the job is then refused: a further run would
    publish without that file.

    With a corpus store, `out` may be None: the records then go to concepts/<product> of the
    store, and their ids start with the product so that they resolve there.
    """
    if out is None:
        id_prefix = product if id_prefix is None else id_prefix
    out = output_folder(None if out is None else os.fspath(out), CONCEPTS, product, option="--out")
    if out is None:
        raise ApiSpecError(f"--out is required unless {SETTING} is set")
    job = store.load(job_id)
    handler = ApiHandler()
    broken = [e for e in job.entries if e.get("failed_handler") == handler.name]
    if broken:
        raise ApiSpecError(f"the {handler.name} handler failed on files of job {job_id}, so "
                           f"correct the cause and scan the folder again: {_listed(broken)}")
    claimed = [e for e in job.entries if e["state"] == CLAIMED and e["handler"] == handler.name]
    if not claimed:
        raise ApiSpecError(f"job {job_id} has no file claimed by the api handler")
    root = Path(str(job.record["root"]))
    changed = [e for e in claimed if not _unchanged(root, e)]
    if changed:
        raise ApiSpecError(f"changed since the scan, so scan the folder again: {_listed(changed)}")
    try:
        summary = handler.extract(root, claimed, out, product, id_prefix=id_prefix, plugin=plugin)
    except RunError as error:
        # A problem may quote a specification, and the reply goes to the assistant.
        error.problems = [masking.message(p) for p in error.problems]
        error.args = (masking.message(error),)
        _record_failures(store, job_id, handler.name, claimed, error)
        raise
    waiting = [e for e in job.entries
               if e["state"] == AMBIGUOUS and handler.name in e["candidates"]]  # type: ignore[operator]
    return {"job": job_id, **summary, "candidates_not_built": len(waiting),
            "out": shown(Path(out).expanduser().resolve())}
