"""A person restores an element from the left-out list with a correction.

The correction has the shape of the corpus (`hive.gen.corrections`): `corrects` names the
element, and the rationale says why. It stays in the job under `corrections/`, and a
decision records the actor `person`, so every later pass keeps the element.
"""
from __future__ import annotations

import re
from datetime import UTC, datetime

from hive.gen.corrections import record_to_correction
from hive.ingest import records as records_store
from hive.ingest.bloat import rules
from hive.ingest.bloat.clean import Loaded, clean, counts, load
from hive.ingest.document.tracked import KIND
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import BLOAT, PERSON, RESTORE, Decision, LadderError, last_number
from hive.ingest.ledger import LEFT_OUT, MASKED, Entry
from hive.ingest.masking import message
from hive.ingest.names import shown
from hive.ingest.records import Records

_DIRECTORY = "corrections"


def _find(records: Records, element: str) -> tuple[Loaded, Entry]:
    """The record and the entry of an element, as they stand now."""
    for record in load(records):
        if element.partition("#")[0] != record.cite:
            continue
        for entry in records.elements(record.version):
            if entry["id"] == element:
                return record, entry
    raise LadderError(
        f"no element {element!r} in a record of this job. A record made without "
        f"{records_store.BLOCKS} cannot be restored: extract it into a new job.")


def _refuse(entry: Entry) -> None:
    element = entry["id"]
    if entry["state"] != LEFT_OUT:
        raise LadderError(f"{element} is not left out")
    if entry["kind"] == MASKED:
        raise LadderError(f"{element} is a masked value: a secret is not restored")
    if entry["kind"] == KIND:
        raise LadderError(f"{element} is a tracked change: restore the text that holds it")
    if not ("rule" in entry or entry.get("text") or entry.get("sha256")):
        raise LadderError(f"{element} holds no content to restore")


def _unit(decisions: list[Decision], record: Loaded, entry: Entry) -> list[str]:
    """What comes back together: an empty section is its heading and what stands under it."""
    decision = next((d for d in decisions
                     if d.kind == BLOAT and d.id == entry.get("decision")), None)
    element = str(entry["id"])
    if decision is None or decision.rules.get(element) != rules.EMPTY_SECTION:
        return [element]
    own = str(record.by_id[element].get("section"))
    return [e for e in decision.elements
            if e in record.by_id and str(record.by_id[e].get("section")) == own]


def _card(element: str, product: str, reason: str) -> str:
    return record_to_correction({
        "title": f"Restore {element}"[:240], "corrects": element, "product": product,
        "description": "An element that was left out belongs in the record.",
        "correction": f"Restore `{element}` to its record.", "rationale": reason,
        "status": "approved", "timestamp": datetime.now(UTC).isoformat(timespec="seconds")})


def restore(store: JobStore, job_id: str, element: str, reason: str) -> dict[str, object]:
    """Bring a left-out element back, with a correction that holds the reason."""
    reason = message(" ".join(reason.split()))[:1000]
    if not reason:
        raise LadderError("give a reason for the correction")
    with store.locked(job_id):
        job = store.load(job_id)
        records = Records(job.ledger_path.parent)
        record, entry = _find(records, element)
        _refuse(entry)
        unit = _unit(job.decisions, record, entry)
        number = last_number(job.decisions) + 1
        decision = Decision.new(f"d-{number:04d}", RESTORE, [record.file], {})
        decision.elements = unit
        directory = job.ledger_path.parent / _DIRECTORY
        directory.mkdir(exist_ok=True)
        name = re.sub(r"[^\w.-]+", "-", element.partition("#")[2])[:80]
        path = directory / f"{decision.id}-{name}.md"
        path.write_text(_card(element, records.namespace() or "", reason), encoding="utf-8")
        relative = path.relative_to(job.ledger_path.parent).as_posix()
        decision.step(PERSON, "decided", answer=RESTORE, why=reason, correction=relative)
        decision.decide(PERSON, RESTORE, reason)
        store.save_decision(job_id, decision)
        clean(store.load(job_id))
        elements = [e for r in load(records) for e in records.elements(r.version)]
    return {"job": job_id, "restored": unit, "correction": shown(path),
            "bloat": counts(elements)}
