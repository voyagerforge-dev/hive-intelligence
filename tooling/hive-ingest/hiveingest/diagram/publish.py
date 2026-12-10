"""Write where things stand: the diagram records and ledger, the figures of the document
records, and the register of settled pictures.

Every change of a diagram decision or transcription ends here. Writing twice changes nothing
more.
"""
from __future__ import annotations

import json
from collections.abc import Sequence

import yaml

from hiveingest import ledger
from hiveingest import records as records_store
from hiveingest.bloat.clean import clean, undone
from hiveingest.diagram.resolve import (
    DECORATION,
    LABELS,
    PREVIEW,
    REJECT,
    TABLE_READ,
    TRANSCRIPT,
    UNREAD,
    WRONG,
    Picture,
    Resolved,
    resolve,
)
from hiveingest.diagram.state import DiagramState, Register
from hiveingest.document import render
from hiveingest.jobs import Job, JobStore
from hiveingest.ladder import CHECK, CODE, WAITING_CLAUDE, WAITING_PERSON
from hiveingest.records import Records


class _Dumper(yaml.SafeDumper):
    """Records are read by people: a text of several lines is written as its lines."""


_Dumper.add_representer(str, lambda dumper, text: dumper.represent_scalar(
    "tag:yaml.org,2002:str", text, style="|" if "\n" in text else None))


def _yaml(record: dict) -> str:
    return yaml.dump(record, Dumper=_Dumper, sort_keys=False, allow_unicode=True, width=100)


def namespace_of(job: Job) -> str:
    return Records(job.ledger_path.parent).namespace() or ""


def current(job: Job) -> Resolved | None:
    """Where the diagrams of a job stand now, or None when it has had no diagram run."""
    state = DiagramState(job.ledger_path.parent)
    return resolve(job, state, namespace_of(job)) if state.exists() else None


def unread(job: Job) -> set[str]:
    """The ids of the decisions about a transcription that is not read. What they quote is not
    masked either, so no reply holds them."""
    refs = DiagramState(job.ledger_path.parent).unmasked()
    return {d.id for d in job.decisions if ":".join(d.ref.split(":")[:2]) in refs}


def _close_moot(store: JobStore, job: Job, resolved: Resolved) -> bool:
    """A decision asks nothing about a transcription that is not read, and a check of a
    transcription asks nothing once its picture is judged to be decoration."""
    gone = {p.sha256 for p in resolved.pictures.values() if p.state == DECORATION}
    dropped = unread(job)
    whys = {d.id: "the picture was judged decoration: there is nothing left to check"
            for d in job.decisions if d.kind == CHECK and d.ref.partition(":")[0] in gone}
    whys.update({i: "the transcription was kept before masking: it is not read" for i in dropped})
    moot = [d for d in job.decisions
            if d.id in whys and d.status in (WAITING_CLAUDE, WAITING_PERSON)]
    for decision in moot:
        why, answer = whys[decision.id], REJECT if decision.kind == CHECK else WRONG
        decision.step(CODE, "decided", answer=answer, why=why)
        decision.decide(CODE, answer, why)
        store.save_decision(str(job.record["job"]), decision)
    return bool(moot)


def _figure_verdict(picture: Picture, place: dict) -> dict[str, object]:
    if picture.state == DECORATION:
        return {"state": ledger.LEFT_OUT, "reason": f"decoration: {picture.reason}",
                "actor": picture.actor, "diagram": None}
    if picture.state in (TRANSCRIPT, LABELS, TABLE_READ, PREVIEW):
        return {"state": ledger.RECORDED, "reason": None, "actor": None,
                "diagram": picture.record}
    if picture.state == UNREAD and not (picture.reading and picture.reading.get("gap")):
        return {**place["original"], "actor": None, "diagram": None}
    return {"state": ledger.GAP, "reason": picture.reason, "actor": None, "diagram": None}


def _apply(entry: dict, verdict: dict[str, object]) -> None:
    for key, value in verdict.items():
        if value is None:
            entry.pop(key, None)
        else:
            entry[key] = value


def _documents(job: Job, pictures: Sequence[Picture]) -> None:
    records = Records(job.ledger_path.parent)
    places: dict[str, list[tuple[dict, Picture]]] = {}
    for picture in pictures:
        for place in picture.places:
            if "record" in place:
                places.setdefault(place["version"], []).append((place, picture))
    changed = False
    for relative, found in places.items():
        version = records.job / relative
        if not (version / records_store.RECORD).is_file():
            continue
        header = records.header(version)
        # A verdict of the diagram run lies under the removals and restores of the bloat pass.
        elements = undone(records.elements(version))
        text = (version / records_store.TEXT).read_text(encoding="utf-8")
        before = json.dumps(elements), text
        by_id = {str(e["id"]): e for e in elements}
        figures = {f["id"]: f for f in header["figures"]}
        for place, picture in found:
            verdict = _figure_verdict(picture, place)
            _apply(by_id[f"{place['record']}#{place['figure']}"], verdict)
            _apply(figures[place["figure"]], verdict)
            text = render.marked(text, place["figure"], verdict["diagram"])
        ledger.verify_elements(elements)
        header["elements"] = {state: sum(1 for e in elements if e["state"] == state)
                              for state in ledger.ELEMENT_STATES}
        if (json.dumps(elements), text) == before:
            continue
        changed = True
        records.update(version, {
            records_store.RECORD: yaml.safe_dump(header, sort_keys=False, allow_unicode=True,
                                                 width=100),
            records_store.LEDGER: records_store.lines(elements),
            records_store.TEXT: text})
    if changed:
        clean(job)


def _register(store: JobStore, job: Job, resolved: Resolved) -> None:
    register = Register(store, namespace_of(job))
    records = {r["cite"]: r for r in resolved.records}
    for picture in resolved.pictures.values():
        if picture.reused is not None:
            continue
        entry = {"sha256": picture.sha256, "job": job.record["job"], "actor": picture.actor,
                 "reason": picture.reason}
        if picture.state == DECORATION and not (picture.decision and picture.decision.reused):
            register.keep({**entry, "outcome": DECORATION})
        elif picture.state == TRANSCRIPT:
            record = records[str(picture.record)]
            reviews = {item["id"]: item["review"]
                       for part in ("nodes", "edges", "labels", "rows") for item in record[part]}
            register.keep({**entry, "outcome": TRANSCRIPT, "review": record["review"],
                           "transcription": picture.transcription, "reviews": reviews})


def publish(store: JobStore, job_id: str) -> Resolved | None:
    """Write the outputs of the diagram run of a job. The caller holds the lock of the job."""
    job = store.load(job_id)
    resolved = current(job)
    if resolved is None:
        return None
    if _close_moot(store, job, resolved):
        job = store.load(job_id)
        resolved = current(job)
        assert resolved is not None
    ledger.verify_elements(resolved.ledger)
    DiagramState(job.ledger_path.parent).write_outputs(
        {f"{r['id'].rpartition('/')[2]}@{r['version']}.yaml": _yaml(r)
         for r in resolved.records}, resolved.ledger)
    _documents(job, list(resolved.pictures.values()))
    _register(store, job, resolved)
    return resolved
