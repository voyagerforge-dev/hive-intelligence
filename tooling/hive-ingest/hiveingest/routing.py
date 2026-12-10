"""The first decision on the ladder: which handler takes a file that the claims left open.
`decide` then asks the open questions of the diagram run (`diagram.judge`).

`decide` also puts to Jev each sheet question that an extraction raised (`sheets.questions`).

Code decides when a header row plainly reads as a field mapping. Otherwise Jev chooses between the
candidate handlers, and an unsure Jev hands the file to Claude. The credential check guards only
the content that this decision would send to either of them: if that content may hold credentials,
code leaves the file to no handler. A file that code settles as a mapping has its content
unchecked here. Each file that no handler takes goes to the person queue.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, cast

from hiveapispec import mask
from hivegen.systemone import SystemOne, SystemOnePermanent

from hiveingest import excerpt, ledger, masking
from hiveingest.bloat import judge
from hiveingest.credentials import holds_credentials, named_like_keys
from hiveingest.detect import protected_but_readable
from hiveingest.diagram.judge import judge as judge_diagrams
from hiveingest.jobs import Job, JobStore
from hiveingest.ladder import (
    CODE,
    DECIDED,
    EXCLUDE,
    FAILED_CHECK,
    HANDLER,
    JEV,
    NEEDS_HANDLER,
    NONE,
    OPEN,
    RESCAN,
    UNHANDLED_FILE,
    Decision,
    LadderBug,
    LadderStopped,
    Thresholds,
    configured_model,
    last_number,
    require_calibrated_model,
    resolve_floors,
)
from hiveingest.names import shown
from hiveingest.registry import AMBIGUOUS, UNHANDLED
from hiveingest.selection import sheet_extractable
from hiveingest.sheets import questions
from hiveingest.summary import summarise

OPTIONS = {
    "document": "Prose that a person reads: a design, a specification, notes or an article.",
    "mapping": "A field mapping: at least one sheet maps fields or values of one system or message "
               "to fields, values or rules of another, for example source and target fields, "
               "value translations or JSON mapping columns.",
    "table": "Any other spreadsheet: test scripts, tracking matrices, logs, plans, estimates, "
             "reference lists, data extracts or load templates. No sheet is a field mapping.",
    "diagram": "A drawing or picture: shapes, boxes and connectors.",
    "api": "An API description: operations, requests, schemas or the variables they use.",
    "xml-schema": "An XML schema, or a sample of an XML message of an interface.",
    "dbobject": "SQL that defines or documents database objects.",
    NONE: "None of the other options fits this file.",
}
INSTRUCTIONS = (
    "Which ingest handler should take the file described by `path` and `format`? Judge by what "
    "its content is, as its sheet names, first rows or first lines show it."
)

_SIDE = r" (?:field|attribute|column|element)(?: name)?"
_SOURCE = re.compile(rf"source{_SIDE}")
_TARGET = re.compile(rf"(?:target|destination){_SIDE}")
_FIELD = frozenset({"field", "field name", "json field", "attribute", "attribute name"})
_MAPPING = frozenset({"mapping", "json mapping"})


def mapping_header(sheets: Sequence[excerpt.Sheet]) -> str | None:
    """Why code reads a header row as a field mapping, or None when no header row is that plain.

    The header row of a sheet is its first row with several cells, so a title above it is passed.
    """
    for sheet in sheets:
        header = next((row for row in map(excerpt.filled, sheet.rows) if len(row) > 1), [])
        cells = [(cell, " ".join(cell.casefold().replace("_", " ").split()).strip(" *:"))
                 for cell in header]
        source = next((c for c, n in cells if _SOURCE.fullmatch(n)), None)
        target = next((c for c, n in cells if _TARGET.fullmatch(n)), None)
        if source is None or target is None:
            source = next((c for c, n in cells if n in _FIELD), None)
            target = next((c for c, n in cells if n in _MAPPING), None)
        if source is not None and target is not None:
            return f"sheet {sheet.name!r} has a header row with {source!r} and {target!r}"
    return None


@dataclass(frozen=True)
class Reading:
    """What code found when it looked at a file. At most one of the outcomes is set.

    `unhandled` says why code leaves the file to no handler and no model.
    """

    state: dict[str, Any] | None = None
    mapping: str | None = None
    no_excerpt: str | None = None
    changed: str | None = None
    unhandled: str | None = None
    # The left-out list of the excerpt: each secret that was masked in it, without the value.
    masked: tuple[dict[str, str], ...] = ()


def _left_out(found: Sequence[tuple[str, mask.Span]]) -> tuple[dict[str, str], ...]:
    return tuple({"state": ledger.LEFT_OUT, "actor": CODE, "location": location,
                  "label": span.label, "detector": span.detector} for location, span in found)


def _unchanged(path: Path, digest: str) -> str | None:
    """Why the file is no longer the one the scan listed, or None."""
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            return "it is no longer a regular file"
        with path.open("rb") as handle:
            found = hashlib.file_digest(handle, "sha256").hexdigest()
    except OSError as error:
        return f"it cannot be read: {error.strerror or error}"
    return None if found == digest else "its content changed after the scan"


def _unopened(entry: dict[str, Any]) -> str | None:
    """Why the ladder must not open the file, or None."""
    if named_like_keys(str(entry["path"])):
        return "its name reads like a file of credentials: not opened"
    return None


def _read(root: Path, entry: dict[str, Any]) -> Reading:
    """What code reads in a file that it may open and that is still as the scan listed it."""
    relative, fmt = str(entry["path"]), str(entry["format"])
    path = root / relative
    if fmt not in excerpt.SHEET_FORMATS | excerpt.LINE_FORMATS:
        return Reading(no_excerpt=f"code reads no excerpt of format {fmt}")
    try:
        if fmt in excerpt.SHEET_FORMATS:
            sheets = excerpt.read_sheets(path, fmt, protected_but_readable(entry["evidence"]))
            if not sheets:
                return Reading(unhandled="code cannot read it: it holds no worksheet")
            texts = [cell for sheet in sheets for row in (*sheet.rows, [sheet.name]) for cell in row]
            mapping = mapping_header(sheets) if "mapping" in entry["candidates"] else None
            if mapping:
                return Reading(mapping=mapping)
            held, found = masking.sheets(sheets)
            state = excerpt.sheet_state(shown(relative), fmt, held)
        else:
            texts = excerpt.read_lines(path)
            masked, found = masking.lines(texts)  # before a line is cut short
            state = excerpt.line_state(shown(relative), fmt, masked)
    except Exception as error:  # noqa: BLE001 - the parsers raise many types on hostile bytes
        why = f"code cannot read it: {type(error).__name__}: {error}"
        return Reading(unhandled=masking.message(why)[:200])
    if holds_credentials(texts):
        return Reading(unhandled="its content reads like it holds credentials: not sent to a model")
    return Reading(state=state, masked=_left_out(found))


def _questions(root: Path, group: list[dict[str, Any]],
               ) -> list[tuple[list[dict[str, Any]], Reading]]:
    """The questions that a group of identical files makes, each with what code found.

    A file that changed since the scan is a question of its own. The others share one.
    """
    closed = next(filter(None, map(_unopened, group)), None)
    same: list[dict[str, Any]] = []
    questions: list[tuple[list[dict[str, Any]], Reading]] = []
    for entry in group:
        changed = (None if _unopened(entry)
                   else _unchanged(root / str(entry["path"]), str(entry["sha256"])))
        if changed:
            questions.append(([entry], Reading(changed=changed)))
        else:
            same.append(entry)
    if same:
        reading = Reading(unhandled=closed) if closed else _read(root, same[0])
        questions.append((same, reading))
    return questions


def _decision(number: int, entries: Sequence[dict[str, Any]]) -> Decision:
    candidates = [str(c) for c in entries[0]["candidates"]]
    undescribed = [c for c in candidates if c not in OPTIONS]
    if undescribed:
        raise LadderBug(
            f"the ladder has no description of the handler {', '.join(undescribed)}: add it to "
            "OPTIONS in hiveingest.routing")
    names = [*candidates, NONE]
    return Decision.new(f"d-{number:04d}", HANDLER, [str(e["path"]) for e in entries],
                        {name: OPTIONS[name] for name in names},
                        [*candidates, EXCLUDE, NEEDS_HANDLER])


def _unhandled(number: int, entry: dict[str, Any]) -> Decision:
    decision = Decision.new(f"d-{number:04d}", HANDLER, [str(entry["path"])], {})
    why = shown(entry["reason"])
    decision.step(CODE, "escalated", why=why)
    decision.to_person(UNHANDLED_FILE, [EXCLUDE, NEEDS_HANDLER], why)
    return decision


def _climb(decision: Decision, reading: Reading, jev: Callable[[], SystemOne],
           floors: Thresholds | Mapping[str, Thresholds] | None, model: str) -> None:
    """Take a new decision as far up the ladder as this run can."""
    if reading.changed:
        decision.step(CODE, "escalated", why=reading.changed, check="unchanged since the scan")
        decision.to_person(FAILED_CHECK, [EXCLUDE, RESCAN], reading.changed)
    elif reading.unhandled:
        decision.step(CODE, "decided", answer=NONE, why=reading.unhandled)
        decision.decide(CODE, NONE, reading.unhandled)
    elif reading.mapping:
        decision.step(CODE, "decided", answer="mapping", why=reading.mapping)
        decision.decide(CODE, "mapping", reading.mapping)
    elif reading.no_excerpt:
        decision.step(CODE, "escalated", why=reading.no_excerpt)
        decision.to_claude(reading.no_excerpt)
    else:
        assert reading.state is not None
        handler_floors = resolve_floors(decision.kind, model, floors)
        if reading.masked:
            decision.step(CODE, "masked", masked=list(reading.masked),
                          why=f"{len(reading.masked)} secret value(s) masked in the excerpt")
        decision.step(CODE, "escalated", why="no code rule settles it")
        decision.ask_jev(jev(), reading.state, INSTRUCTIONS, handler_floors, model=model)


def _ask_about_sheet(decision: Decision, jev: Callable[[], SystemOne],
                     floors: Thresholds | Mapping[str, Thresholds] | None, model: str) -> None:
    assert decision.excerpt is not None
    sheet_floors = resolve_floors(decision.kind, model, floors)
    decision.ask_jev(jev(), decision.excerpt, questions.INSTRUCTIONS[decision.kind],
                     sheet_floors, model=model)


def _sheet_questions(job: Job) -> list[Decision]:
    """The sheet questions that `decide` has not taken up, of files that are still extracted."""
    extracted = {str(e["path"]) for e in job.entries if sheet_extractable(e)}
    return [d for d in job.decisions if d.status == OPEN and extracted.intersection(d.subjects)]


def _open_questions(job: Job) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
    """(unhandled entries, groups of ambiguous entries) that no decision covers yet.

    Files with the same content and the same candidates are one question. A file whose extraction
    failed after a decision claimed it is a new question.
    """
    latest = {path: d for d in job.decisions if d.kind == HANDLER for path in d.subjects}
    unhandled: list[dict[str, Any]] = []
    groups: dict[tuple[object, object, tuple[str, ...]], list[dict[str, Any]]] = {}
    for entry in job.entries:
        decision = latest.get(str(entry["path"]))
        if decision and not (decision.status == DECIDED and entry.get("failed_handler")):
            continue
        if entry["state"] == UNHANDLED:
            unhandled.append(dict(entry))
        elif entry["state"] == AMBIGUOUS:
            candidates = cast(list[str], entry["candidates"])
            key = (entry["sha256"], entry["format"], tuple(candidates))
            groups.setdefault(key, []).append(dict(entry))
    return unhandled, list(groups.values())


def decide(store: JobStore, job_id: str, jev: Callable[[], SystemOne],
           thresholds: Thresholds | Mapping[str, Thresholds] | None = None,
           *, model: str | None = None) -> dict[str, object]:
    """Run code and Jev over every open question of a job, and return its summary: which
    handler takes a file, the open questions of the diagram run, which passages of the grey
    zone of the records are bloat, and the sheet questions.

    Each decision is saved as it is made, so a run that stops resumes where it was. `jev` is
    called only when a question first needs Jev.
    """
    chosen_model = configured_model(model)
    require_calibrated_model(chosen_model)
    client: SystemOne | None = None
    asked = transient = 0

    def connected() -> SystemOne:
        nonlocal client
        client = client or jev()
        return client

    def climb(decision: Decision, step: Callable[[], None]) -> None:
        nonlocal asked, transient
        try:
            step()
        except SystemOnePermanent as error:
            raise LadderStopped(
                f"Jev refused the question about {shown(decision.subjects[0])}: {error}. "
                "This is a permanent error, so the run stopped. The decisions made "
                "before it are saved. Correct the Hive Jev key or the request, then "
                "run decide again."
            ) from None
        last = decision.steps[-1]
        asked += last["actor"] == JEV
        transient += bool(last.get("transient"))
        store.save_decision(job_id, decision)

    with store.locked(job_id):
        job = store.load(job_id)
        root = Path(str(job.record["root"]))
        unhandled, groups = _open_questions(job)
        number = last_number(job.decisions)
        try:
            for entry in unhandled:
                number += 1
                store.save_decision(job_id, _unhandled(number, entry))
            for group in groups:
                for files, reading in _questions(root, group):
                    decision = _decision(number + 1, files)
                    climb(decision, partial(_climb, decision, reading, connected,
                                            thresholds, chosen_model))
                    number += 1
            diagrams = judge_diagrams(store, job_id, connected, thresholds, model=chosen_model)
            asked += diagrams["jev_asked"]
            transient += diagrams["jev_transient_errors"]
            sent, failed = judge.run(store, job_id, connected, thresholds, model=chosen_model)
            asked += sent
            transient += failed
            for decision in _sheet_questions(job):
                climb(decision, partial(_ask_about_sheet, decision, connected,
                                        thresholds, chosen_model))
        finally:
            store.publish(job_id)
        summary = summarise(store.load(job_id))
    return {**summary, "run": {"jev_asked": asked, "jev_transient_errors": transient}}
