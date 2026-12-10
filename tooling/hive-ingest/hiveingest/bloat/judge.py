"""The grey zone on the escalation ladder: Jev, then code keeps what Jev does not settle.

Code nominates the passages that read like template text, a legal notice or a sign-off block,
the long passages that two document families share, and the sections with nothing but a
placeholder under their heading. Jev answers the Noul question for each one, in as few requests
as the byte bound allows. The ladder reads the answer against its floors, like every other
answer of Jev. One passage under one heading is one question, however many records hold it.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field

from hivegen.systemone import SystemOne, SystemOnePermanent, json_bytes

from hiveingest import fingerprints
from hiveingest.bloat import rules
from hiveingest.bloat.clean import Loaded, clean, unjudged
from hiveingest.credentials import holds_credentials
from hiveingest.document.record import CONTENTS
from hiveingest.document.text import collapse
from hiveingest.jobs import Job, JobStore
from hiveingest.ladder import (
    BLOAT,
    CODE,
    DECIDED,
    JEV,
    KEEP,
    MODEL,
    REMOVE,
    RULE_BLOAT_SAFE_KEEP,
    Decision,
    LadderStopped,
    Thresholds,
    ask_jev_nouls,
    last_number,
)
from hiveingest.ledger import LEFT_OUT, RECORDED, Entry
from hiveingest.records import Records
from hiveingest.reference import ReferenceIndex

QUESTION = "Does this passage carry product or design content?"
# What a yes and a no of the question mean.
CRITERIA = (
    ("It says something about the product, the system or its design: behaviour, configuration, "
     "data, a requirement, an assumption, a dependency, a decision, an open point or a "
     "reference that a reader needs."),
    ("It is boilerplate or empty: template instructions, a legal or confidentiality notice, a "
     "sign-off or approval request, or a placeholder where content is missing."),
)
OPTIONS = {
    KEEP: "It carries product or design content: it stays in the record.",
    REMOVE: "It is bloat: template text, a legal notice, a sign-off block or an empty "
            "placeholder section. It goes to the left-out list.",
}
CONTEXT = {"task": "Passages of design documents that an ingest run reads. Each question is "
                   "about one passage, with its document, its section and the text around it."}
# A passage that is shorter says too little to call it shared boilerplate.
_SHARED_CHARS = 40
_PASSAGE_CHARS, _AROUND_CHARS = 1500, 200
# One request holds at most this many bytes of questions.
_BATCH_BYTES = 24_000
_NOTHING = "(nothing under the heading)"


@dataclass
class Candidate:
    """One question, and every element that its answer decides."""

    excerpt: dict[str, str]
    # {element: the sort of grey zone that code saw there}
    elements: dict[str, str] = field(default_factory=dict)
    files: dict[str, None] = field(default_factory=dict)


def _key(excerpt: dict[str, str]) -> str:
    what = [collapse(excerpt["section"]), collapse(excerpt["passage"])]
    return hashlib.sha256(json.dumps(what).encode()).hexdigest()


def _passages(record: Loaded) -> Iterator[tuple[Entry, str]]:
    """The passages of the body that stand in the record, in reading order."""
    for block in record.blocks:
        entry = record.by_id[block["element"]]
        plain = str(block["plain"])
        if (entry["state"] == RECORDED and rules.is_passage(entry) and plain.strip()
                and block.get("role") != CONTENTS):
            yield entry, plain


def _settled(record: Loaded) -> set[str]:
    """The elements that no judge can take: a person restored them or a line of them, or the
    check kept them."""
    return {str(e.get("cut_of", e["id"])) for e in record.elements
            if "restored" in e or "check" in e}


def _empty_sections(record: Loaded) -> Iterator[tuple[str, str, list[str]]]:
    """(section id, passage, elements) of each section without subsections that holds nothing
    but placeholders."""
    plain = {b["element"]: str(b["plain"]) for b in record.blocks}
    parents = {s["parent"] for s in record.header["sections"]}
    settled = _settled(record)
    for section in record.header["sections"]:
        name = str(section["id"])
        heading = record.by_id.get(f"{record.cite}#{name}")
        if name in parents or heading is None or heading["state"] != RECORDED:
            continue
        under = [e for e in record.elements
                 if e.get("section") == name and e["id"] != heading["id"]]
        # A figure that is left out can keep its marker or its words in the text, so its
        # section is not empty.
        held = [e for e in under
                if e["state"] != LEFT_OUT or (e["kind"] == "figure" and str(e["id"]) in plain)]
        texts = [plain.get(str(e["id"]), "") for e in held]
        if (not all(e["state"] == RECORDED and rules.is_passage(e) for e in held)
                or not all(rules.placeholder(t) for t in texts)
                or any(rules.changed(t) for t in (*texts, plain.get(str(heading["id"]), "")))
                or not settled.isdisjoint(str(e["id"]) for e in (heading, *held))):
            continue
        under_heading = "\n".join(t for t in texts if t.strip()) or _NOTHING
        elements = [str(e["id"]) for e in (heading, *held) if str(e["id"]) in plain]
        yield name, f"{section['title']}\n{under_heading}", elements


def candidates(loaded: Sequence[Loaded]) -> list[Candidate]:
    """The questions of the grey zone over the records of a job, as no judge has changed them."""
    families: dict[str, set[str]] = {}
    for record in loaded:
        for _, text in _passages(record):
            families.setdefault(collapse(text), set()).add(str(record.header["source"]["family"]))
    found: dict[str, Candidate] = {}

    def add(record: Loaded, section: str, passage: str, around: tuple[str, str],
            elements: dict[str, str]) -> None:
        before, after = ("" if holds_credentials(t.split("\n")) else t for t in around)
        excerpt = {"document": str(record.header["source"]["family"]), "section": section,
                   "passage": passage[:_PASSAGE_CHARS], "before": before[-_AROUND_CHARS:],
                   "after": after[:_AROUND_CHARS]}
        candidate = found.setdefault(_key(excerpt), Candidate(excerpt))
        candidate.elements.update(elements)
        candidate.files[record.file] = None

    for record in loaded:
        titles = {str(s["id"]): str(s["title"]) for s in record.header["sections"]}
        passages = list(_passages(record))
        empty: set[str] = set()
        settled = _settled(record)
        for name, passage, elements in _empty_sections(record):
            empty.add(name)
            add(record, titles[name], passage, ("", ""),
                dict.fromkeys(elements, rules.EMPTY_SECTION))
        for at, (entry, text) in enumerate(passages):
            name = str(entry.get("section", ""))
            if name in empty or rules.changed(text) or str(entry["id"]) in settled:
                continue
            rule = rules.signal(text)
            if rule is None and len(collapse(text)) >= _SHARED_CHARS and len(
                    families[collapse(text)]) > 1:
                rule = rules.TEMPLATE
            if rule is None:
                continue
            around = (passages[at - 1][1] if at else "",
                      passages[at + 1][1] if at + 1 < len(passages) else "")
            add(record, titles.get(name, ""), text, around, {str(entry["id"]): rule})
    return list(found.values())


def _batches(asked: Sequence[Decision]) -> Iterator[list[Decision]]:
    batch: list[Decision] = []
    size = 0
    for decision in asked:
        more = json_bytes(decision.question)
        if batch and size + more > _BATCH_BYTES:
            yield batch
            batch, size = [], 0
        batch.append(decision)
        size += more
    if batch:
        yield batch


def _open(job: Job) -> list[Decision]:
    """A new decision for each question that no decision covers yet. An element that a record
    holds anew, with a passage that was judged before, joins the decision on that passage."""
    held = {d.ref: d for d in job.decisions if d.kind == BLOAT}
    covered = {element for d in held.values() for element in d.elements}
    number = last_number(job.decisions)
    changed: list[Decision] = []
    for candidate in candidates(unjudged(Records(job.ledger_path.parent), job.decisions)):
        new = {e: rule for e, rule in candidate.elements.items() if e not in covered}
        if not new:
            continue
        ref = _key(candidate.excerpt)
        decision = held.get(ref)
        if decision is None:
            number += 1
            decision = Decision.new(f"d-{number:04d}", BLOAT, list(candidate.files), OPTIONS)
            decision.ref, decision.question = ref, candidate.excerpt
        decision.subjects = list(dict.fromkeys((*decision.subjects, *candidate.files)))
        decision.elements = [*decision.elements, *new]
        decision.rules.update(new)
        changed.append(decision)
    return changed


def _safe_keep_why(decision: Decision) -> str:
    jev_step = next((s for s in reversed(decision.steps) if s["actor"] == JEV), None)
    if jev_step is not None and "answer" in jev_step:
        answer = str(jev_step["answer"])
        probability = float(jev_step["probabilities"][answer])
        if answer == REMOVE:
            return (f"Jev answered remove ({probability:.2f}); "
                    "boilerplate is keep-only so passage stays")
        return (f"Jev was unsure ({answer} {probability:.2f}); "
                "boilerplate is keep-only so passage stays")
    return f"{decision.escalation}; boilerplate is keep-only so passage stays"


def judge(store: JobStore, job_id: str, jev: Callable[[], SystemOne],
          floors: Thresholds | None = None,
          *, model: str = MODEL,
          reference: ReferenceIndex | None = None) -> tuple[int, int, int]:
    """Ask the ladder every open question of the grey zone. Returns (questions put to Jev,
    transient errors, reused from reference). The caller holds the lock of the job."""
    asked: list[Decision] = []
    reused = 0
    for decision in _open(store.load(job_id)):
        if decision.steps:  # judged before: only its elements grew
            store.save_decision(job_id, decision)
        elif holds_credentials(decision.question["passage"].split("\n")):
            why = "the passage reads like it holds a credential: not sent to a model"
            decision.step(CODE, "decided", answer=KEEP, why=why)
            decision.decide(CODE, KEEP, why)
            store.save_decision(job_id, decision)
        else:
            decision.fingerprints = fingerprints.bloat_fingerprints(
                decision.question["passage"], ref=decision.ref)
            match = (
                reference.lookup(BLOAT, decision.fingerprints, allowed_choices={KEEP, REMOVE})
                if reference is not None
                else None
            )
            if match is not None and match.entry.choice is not None:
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
                reused += 1
                store.save_decision(job_id, decision)
                continue
            decision.step(CODE, "escalated",
                          why=f"it reads like {', '.join(sorted(set(decision.rules.values())))}")
            asked.append(decision)
    transient = sent = 0
    for batch in _batches(asked):
        try:
            transient += ask_jev_nouls(
                jev(), CONTEXT, [(d, {"question": QUESTION, **d.question}) for d in batch],
                CRITERIA, (KEEP, REMOVE), floors, model=model)
        except SystemOnePermanent as error:
            raise LadderStopped(
                f"Jev refused the questions about the grey zone: {error}. This is a permanent "
                "error, so the run stopped. The decisions made before it are saved. Correct "
                "the Hive Jev key or the request, then run decide again.") from None
        sent += len(batch)
        for decision in batch:
            if decision.status != DECIDED:
                decision.settle_by_rule(RULE_BLOAT_SAFE_KEEP, KEEP, _safe_keep_why(decision))
            store.save_decision(job_id, decision)
    return sent, transient, reused


def run(store: JobStore, job_id: str, jev: Callable[[], SystemOne],
        floors: Thresholds | None = None,
        *, model: str = MODEL,
        reference: ReferenceIndex | None = None) -> tuple[int, int, int]:
    """The code rules, then the grey zone, then the removals that stand now."""
    clean(store.load(job_id))
    try:
        return judge(store, job_id, jev, floors, model=model, reference=reference)
    finally:
        clean(store.load(job_id))
