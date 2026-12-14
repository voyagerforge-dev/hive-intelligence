"""Where each placement stands, and the placement ledger of a job, `placements.jsonl`.

The ledger is written again from the decisions, so it names the actor of each placement and the
probability that Jev gave. A placement proposes a change. Nothing writes it into a corpus.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Sequence

from hiveingest.jobs import Job, JobStore
from hiveingest.ladder import (
    CARD_OVERRIDE,
    CODE,
    DECIDED,
    DUPLICATE,
    EXCLUDE,
    FAILED_CHECK,
    JEV,
    NEW_CONCEPT,
    OPEN,
    PERSON,
    PLACEMENT,
    WAITING_CLAUDE,
    Decision,
)
from hiveingest.placement.identifiers import GAP, HOLDINGS, UNKNOWN
from hiveingest.records import DOCUMENTS, MAPPINGS, TABLES, Records

LEDGER = "placements.jsonl"

FILL, EXTEND, CORRECT = "fill a gap", "extend", "correct"
# The outcomes of a placement that is not finished.
CHANGE_WAITING, EXCLUDED = "change waiting", "excluded"
FOR_WRITER, FOR_PERSON = "waiting for card writer", "waiting for a person"


def placements(decisions: Sequence[Decision]) -> list[Decision]:
    return [d for d in decisions if d.kind == PLACEMENT]


def needs_target(decision: Decision) -> bool:
    """Whether a placement waits for the card writer to pick its target and write its change."""
    return decision.kind == PLACEMENT and decision.status == WAITING_CLAUDE


def target(decision: Decision) -> str | None:
    """The card, `new concept` or `duplicate, skip` that stands, or None."""
    return decision.choice if decision.status == DECIDED and decision.choice != EXCLUDE else None


def change(decision: Decision) -> dict | None:
    return decision.placement.get("change")


def waits_for_change(decision: Decision) -> bool:
    return needs_target(decision) or (
        target(decision) not in (None, DUPLICATE) and change(decision) is None
    )


def allowed_for(decision: Decision, chosen: str) -> list[str]:
    """The changes that Claude can write for a placement given a target choice.

    A duplicate takes no prose change. A new concept needs a new card, which fills a gap in the
    corpus. On a card, code settles what it can read: an element that no card of the scope holds
    fills a gap, and one that a card holds does not, unless the chosen card says that it has an
    open question. Only judgment says that a card contradicts the element.
    """
    if chosen == DUPLICATE:
        return []
    if chosen == NEW_CONCEPT:
        return [FILL]
    holding = decision.placement["holding"]
    if holding == GAP:
        return [FILL, CORRECT]
    if holding == UNKNOWN or decision.placement["cards"][chosen]["open_question"]:
        return [FILL, EXTEND, CORRECT]
    return [EXTEND, CORRECT]


def allowed(decision: Decision) -> list[str]:
    """The changes that Claude can write for a placement that has a target."""
    return allowed_for(decision, str(target(decision)))


def check_duplicate(decision: Decision) -> None:
    """A duplicate is skipped only if the cards hold every name of the element. A model that says
    otherwise failed a check, and a person settles it: nothing is lost in silence."""
    missing = decision.placement.get("missing")
    if target(decision) != DUPLICATE or decision.actor == PERSON or not missing:
        return
    why = (f"{decision.actor} says that a card holds everything, but no card holds "
           f"{', '.join(missing[:10])}")
    decision.step(CODE, "escalated", why=why, check="duplicate")
    decision.to_person(FAILED_CHECK, [*decision.options, EXCLUDE], why)
    decision.actor = decision.choice = None


def jev(decision: Decision) -> dict | None:
    """The last answer of Jev on a placement."""
    return next((s for s in reversed(decision.steps) if s["actor"] == JEV and "answer" in s), None)


def outcome(decision: Decision) -> str:
    if needs_target(decision):
        return FOR_WRITER
    if decision.status != DECIDED:
        return FOR_PERSON
    if decision.choice == EXCLUDE:
        return EXCLUDED
    if decision.choice == DUPLICATE:
        return DUPLICATE
    written = change(decision)
    return str(written["kind"]) if written else CHANGE_WAITING


def entry(decision: Decision, decisions: Sequence[Decision]) -> dict[str, object]:
    """The line of the placement ledger for one placement."""
    said, written = jev(decision), change(decision) or {}
    override = decision.placement.get("override")
    person = next((d.choice for d in decisions
                   if d.id == override and d.person_kind == CARD_OVERRIDE and d.status == DECIDED),
                  None)
    prob = None
    if said:
        probs = said.get("probabilities")
        if isinstance(probs, dict) and said["answer"] in probs:
            prob = probs[said["answer"]]
        else:
            prob = said.get("confidence")
    row: dict[str, object] = {
        "element": decision.ref,
        "decision": decision.id,
        "scope": decision.placement["scope"],
        "holding": decision.placement["holding"],
        "status": decision.status,
        "actor": decision.actor,
        "jev_answer": said["answer"] if said else None,
        "probability": prob,
        "target": target(decision),
        "outcome": outcome(decision),
        "text": written.get("text"),
        "reason": written.get("reason"),
        "override": override,
        "person": person,
    }
    if decision.reused:
        row["reused"] = dict(decision.reused)
    return row


def counts(decisions: Sequence[Decision]) -> dict[str, object]:
    """How many placements hold what, and where they stand."""
    held = Counter(d.placement["holding"] for d in decisions)
    stands = Counter(outcome(d) for d in decisions)
    return {"holding": {h: held[h] for h in HOLDINGS},
            "outcomes": dict(sorted(stands.items()))}


def _extracted_cites(job: Job, kind: str) -> list[str]:
    records = Records(job.ledger_path.parent, kind)
    return sorted(str(records.header(version)["cite"]) for version in records.all())


def unplaced_summary(job: Job, *, limit: int = 10) -> dict[str, object]:
    """Compare extracted document/mapping/table records against placement decisions.

    Any extracted record that was neither placed, explicitly excluded, nor settled as duplicate is
    surfaced deterministically so partial placement cannot silently appear complete.
    """
    docs = _extracted_cites(job, DOCUMENTS)
    mappings = _extracted_cites(job, MAPPINGS)
    tables = _extracted_cites(job, TABLES)
    all_records = sorted((*docs, *mappings, *tables))

    accounted = {
        d.ref.partition("#")[0]
        for d in placements(job.decisions)
        if d.ref and d.status != OPEN
    }
    unplaced_docs = [cite for cite in docs if cite not in accounted]
    unplaced_recs = [cite for cite in all_records if cite not in accounted]
    return {
        "extracted_records": len(all_records),
        "placed_records": len(all_records) - len(unplaced_recs),
        "placement_complete": len(all_records) > 0 and len(unplaced_recs) == 0,
        "unplaced_documents": {
            "count": len(unplaced_docs),
            "listed": unplaced_docs[:limit],
            "not_listed": max(0, len(unplaced_docs) - limit),
        },
        "unplaced_records": {
            "count": len(unplaced_recs),
            "listed": unplaced_recs[:limit],
            "not_listed": max(0, len(unplaced_recs) - limit),
        },
    }


def publish(store: JobStore, job_id: str) -> Job:
    """Write the placement ledger of a job from its decisions. The caller holds its lock."""
    job = store.load(job_id)
    found = placements(job.decisions)
    if found:
        path = store.directory / job_id / LEDGER
        staging = path.with_name(f".{LEDGER}.writing")
        staging.write_text("".join(json.dumps(entry(d, job.decisions), ensure_ascii=False) + "\n"
                                   for d in found), encoding="utf-8")
        staging.replace(path)
    return job
