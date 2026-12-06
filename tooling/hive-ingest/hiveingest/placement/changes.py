"""The changes that Claude writes for the placements: fill a gap, extend a card or correct it.

Claude reads the chosen card and writes the change. A correction contradicts a card, so it goes
to a person as a draft correction of it. Claude can also dispute a place that Jev chose, and a
person then settles it. A change stays in the job: nothing writes it into the corpus.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence

from hiveingest import queues
from hiveingest.excerpt import bounded
from hiveingest.jobs import Job, JobStore
from hiveingest.ladder import CLAUDE, JEV, Decision, LadderError
from hiveingest.masking import message
from hiveingest.names import shown
from hiveingest.placement import state
from hiveingest.summary import ladder_counts

PENDING_LIMIT = 5
_EXCERPT_BYTES = 4000
_TEXT_CHARS = 4000


def _waiting(decision: Decision) -> dict[str, object]:
    chosen = str(state.target(decision))
    card = decision.placement["cards"].get(chosen)
    entry: dict[str, object] = {
        "id": decision.id, "element": decision.ref, "target": chosen,
        "chosen_by": decision.actor,
        "holding": decision.placement["holding"], "allowed": state.allowed(decision),
        "record": shown(decision.view),
        "excerpt": bounded(decision.placement["element"], _EXCERPT_BYTES)}
    if card is None:
        return {**entry, "card": None}
    if card["withheld"]:
        entry.update(card=None, card_withheld="it reads like it holds a credential: do not open it")
    else:
        entry["card"] = shown(card["path"])
    return {**entry, "holds": card["holds"], "missing": card["missing"]}


def pending_changes(store: JobStore, job_id: str,
                    limit: int = PENDING_LIMIT) -> dict[str, object]:
    """The placements that wait for the change of Claude, a few at a time: the card to read,
    what it holds of the element and the changes allowed."""
    if limit < 1:
        raise LadderError(f"the limit must be 1 or more, got {limit}")
    job = store.load(job_id)
    waiting = [d for d in state.placements(job.decisions) if state.waits_for_change(d)]
    return {"job": job_id, "count": len(waiting),
            "changes": [_waiting(d) for d in waiting[:limit]],
            "not_listed": max(0, len(waiting) - limit)}


def _text(decision: Decision, given: Mapping[str, object], name: str) -> str:
    value = given.get(name)
    if not isinstance(value, str) or not value.strip():
        raise LadderError(f"decision {decision.id}: give a {name}")
    # A change quotes the record, and records and later replies hold it.
    return message(value.strip())[:_TEXT_CHARS]


def _checked(job: Job, changes: Sequence[Mapping[str, object]]) -> list[tuple[Decision, dict]]:
    """Each change with its placement. All are checked before one is applied."""
    found = {d.id: d for d in state.placements(job.decisions)}
    checked: dict[str, tuple[Decision, dict]] = {}
    for given in changes:
        decision = found.get(str(given.get("id")))
        if decision is None or not state.waits_for_change(decision):
            raise LadderError(f"no placement {given.get('id')!r} of this job waits for a change")
        if decision.id in checked:
            raise LadderError(f"decision {decision.id} is changed twice")
        reason = _text(decision, given, "reason")
        if "dispute" in given:
            other = given["dispute"]
            if decision.actor != JEV:
                raise LadderError(
                    f"decision {decision.id}: {decision.actor} chose the place. You can dispute "
                    "only a place that Jev chose")
            if other not in decision.options or other == decision.choice:
                raise LadderError(
                    f"decision {decision.id}: dispute with another place: "
                    f"{'; '.join(o for o in decision.options if o != decision.choice)}")
            checked[decision.id] = (decision, {"dispute": other, "reason": reason})
            continue
        kind = given.get("change")
        if kind not in state.allowed(decision):
            raise LadderError(
                f"decision {decision.id}: {kind!r} is not a change that it allows. Choose one of "
                f"{', '.join(state.allowed(decision))}")
        checked[decision.id] = (decision, {
            "kind": kind, "text": _text(decision, given, "text"), "reason": reason})
    return list(checked.values())


def write_changes(store: JobStore, job_id: str,
                  changes: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Take the changes that Claude wrote. Each is an `id`, a `change`, its `text` and a
    `reason`; or, for a place that Jev chose, an `id`, a `dispute` with another place and a
    `reason`. One bad change applies none."""
    with store.locked(job_id):
        checked = _checked(store.load(job_id), changes)
        written = disputed = 0
        for decision, given in checked:
            if "dispute" in given:
                decision.claude_disputes(str(given["dispute"]), given["reason"])
                disputed += 1
            else:
                decision.step(CLAUDE, "wrote", answer=given["kind"], why=given["reason"])
                decision.placement["change"] = given
                if given["kind"] == state.CORRECT:
                    card = str(decision.choice)
                    decision.placement["override"] = queues.queue_card_override(
                        store, job_id, card=card,
                        product=str(decision.placement["cards"][card]["product"]),
                        correction=given["text"], rationale=given["reason"],
                        evidence=[decision.ref, f"source file: {decision.subjects[0]}"])
                written += 1
            store.save_decision(job_id, decision)
        job = state.publish(store, job_id)
        store.publish(job_id)
    found = state.placements(job.decisions)
    return {"job": job_id, "written": written, "disputed": disputed,
            "outcomes": state.counts(found)["outcomes"],
            "changes_waiting": sum(1 for d in found if state.waits_for_change(d)),
            **ladder_counts(job)}
