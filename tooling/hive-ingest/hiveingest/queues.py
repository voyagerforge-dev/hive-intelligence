"""The two queues above Jev: what waits for Claude, and what waits for a person.

Claude is the session that calls these. It reads the waiting decisions and gives its answers back.
It is not shown what Jev answered, so its answer is its own. A person answers the four kinds of
item of `ladder.PERSON_KINDS`, and later phases report their failed checks and card overrides
here.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from hiveingest.bloat.clean import clean
from hiveingest.diagram.publish import current, publish, unread
from hiveingest.diagram.resolve import WAIT_TRANSCRIPTION
from hiveingest.excerpt import bounded
from hiveingest.jobs import Job, JobStore
from hiveingest.ladder import (
    BLOAT,
    CARD_OVERRIDE,
    CHECK,
    CHECK_CONFIRM,
    CODE,
    EXCLUDE,
    FAILED_CHECK,
    PERSON_KINDS,
    PICTURE,
    PLACEMENT,
    RESCAN,
    WAITING_CLAUDE,
    WAITING_PERSON,
    Decision,
    LadderError,
    last_number,
)
from hiveingest.masking import message
from hiveingest.names import shown
from hiveingest.placement import state as placement
from hiveingest.summary import LIST_LIMIT, ladder_counts, queue_counts

# How many decisions one reply hands to Claude, and how much of each excerpt.
PENDING_LIMIT = 5
EXCERPT_BYTES = 2500
# A placement shows the element and each candidate card.
_PLACEMENT_BYTES = 6000
_FILES = 3


def _files(decision: Decision) -> dict[str, object]:
    listed: dict[str, object] = {
        "files": [shown(s) for s in decision.subjects[:_FILES]],
        "files_not_listed": max(0, len(decision.subjects) - _FILES)}
    if decision.elements:
        listed.update(elements=decision.elements[:_FILES],
                      elements_not_listed=max(0, len(decision.elements) - _FILES))
    return listed


def _excerpt(decision: Decision) -> dict[str, object]:
    if decision.excerpt is None:
        return {"excerpt": None}
    if decision.kind == CHECK:
        flagged = list(decision.excerpt.get("flagged_labels", []))
        listed = bounded({"flagged_labels": flagged}, EXCERPT_BYTES)["flagged_labels"]
        return {"excerpt": {"flagged_labels": listed,
                            "flagged_labels_not_listed": len(flagged) - len(listed)}}
    limit = _PLACEMENT_BYTES if decision.kind == PLACEMENT else EXCERPT_BYTES
    return {"excerpt": bounded(decision.excerpt, limit)}


def _cards(decision: Decision) -> dict[str, object]:
    """The file of each card that a placement offers, for Claude to read."""
    if decision.kind != PLACEMENT:
        return {}
    return {"element": decision.ref, "cards": {
        card: ("withheld: it reads like it holds a credential" if held["withheld"]
               else shown(held["path"]))
        for card, held in decision.placement["cards"].items()}}


def pending(store: JobStore, job_id: str, limit: int = PENDING_LIMIT) -> dict[str, object]:
    """The decisions that wait for Claude, a few at a time. A picture that waits is not here:
    `pending_pictures` shows it, and `transcribe_pictures` answers it."""
    if limit < 1:
        raise LadderError(f"the limit must be 1 or more, got {limit}")
    job = store.load(job_id)
    hidden = unread(job)
    waiting = [d for d in job.decisions
               if d.status == WAITING_CLAUDE and d.kind != PICTURE and d.id not in hidden]
    diagrams = current(job)
    return {
        "job": job_id,
        "count": len(waiting),
        "decisions": [
            {"id": d.id, "kind": d.kind, **_files(d), **({"about": d.about} if d.about else {}),
             "path": shown(d.view or Path(str(job.record["root"])) / d.subjects[0]),
             "options": d.options, "why": d.escalation, **_excerpt(d), **_cards(d)}
            for d in waiting[:limit]
        ],
        "not_listed": max(0, len(waiting) - limit),
        "pictures_waiting": sum(1 for p in diagrams.pictures.values()
                                if p.state == WAIT_TRANSCRIPTION) if diagrams else 0,
    }


def _find(job: Job, decision_id: object, status: str, waits_for: str) -> Decision:
    decision = next((d for d in job.decisions if d.id == decision_id), None)
    if decision is None:
        raise LadderError(f"job {job.record['job']} has no decision {decision_id!r}")
    if decision.status != status:
        raise LadderError(f"decision {decision.id} is not waiting for {waits_for}")
    return decision


def _check(decision: Decision, choice: object, reason: object,
           options: Sequence[str]) -> tuple[str, str]:
    if choice not in options:
        raise LadderError(
            f"decision {decision.id}: {choice!r} is not an option. Choose one of "
            f"{', '.join(options)}.")
    if not isinstance(reason, str) or not reason.strip():
        raise LadderError(f"decision {decision.id}: give a reason for the answer")
    # A reason may quote a file, and records and later replies hold it.
    return str(choice), message(" ".join(reason.split()))[:1000]


def _confirmed(decision: Decision, choice: str, value: object) -> list[str]:
    if decision.kind != CHECK:
        if value is not None:
            raise LadderError(
                f"decision {decision.id}: 'confirmed' applies only to a picture check")
        return []
    if value is None:
        if choice == CHECK_CONFIRM:
            raise LadderError(
                f"decision {decision.id}: to confirm a check, give 'confirmed': every flagged "
                "label that a fresh look at the picture confirms")
        return []
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise LadderError(f"decision {decision.id}: 'confirmed' must be a list of labels")
    return [message(" ".join(item.split())) for item in value]


def answer(store: JobStore, job_id: str,
           answers: Sequence[Mapping[str, object]]) -> dict[str, object]:
    """Take Claude's answers. All of them are checked first: one bad answer applies none."""
    with store.locked(job_id):
        job = store.load(job_id)
        checked: dict[str, tuple[Decision, str, str, list[str]]] = {}
        for given in answers:
            decision = _find(job, given.get("id"), WAITING_CLAUDE, "Claude")
            if decision.kind == PICTURE:
                raise LadderError(
                    f"decision {decision.id} is about a picture: look at it and answer with "
                    "transcribe_pictures")
            if decision.id in checked:
                raise LadderError(f"decision {decision.id} is answered twice")
            choice, reason = _check(
                decision, given.get("choice"), given.get("reason"), list(decision.options))
            confirmed = _confirmed(decision, choice, given.get("confirmed"))
            checked[decision.id] = (decision, choice, reason, confirmed)
        for decision, choice, reason, confirmed in checked.values():
            if decision.kind == CHECK:
                decision.claude_checks(choice, reason, confirmed)
            else:
                decision.claude_answers(choice, reason)
            if decision.kind == PLACEMENT:
                placement.check_duplicate(decision)
            store.save_decision(job_id, decision)
        placement.publish(store, job_id)
        diagrams = publish(store, job_id)
        if any(d.kind == BLOAT for d, _, _, _ in checked.values()):
            clean(store.load(job_id))
        store.publish(job_id)
        counts = ladder_counts(store.load(job_id))
    to_person = sum(1 for d, _, _, _ in checked.values() if d.status == WAITING_PERSON)
    return {"job": job_id, "answered": len(checked), "decided": len(checked) - to_person,
            "sent_to_person": to_person, **counts,
            **({"next": "decide"} if diagrams and diagrams.questions else {})}


def person_queue(store: JobStore, job_id: str) -> dict[str, object]:
    """The items that wait for a person, each with its draft card."""
    job = store.load(job_id)
    hidden = unread(job)
    decisions = [d for d in job.decisions if d.id not in hidden]
    waiting = [d for d in decisions if d.status == WAITING_PERSON]
    listed = [d for kind in PERSON_KINDS
              for d in [w for w in waiting if w.person_kind == kind][:LIST_LIMIT]]
    return {
        "job": job_id,
        **queue_counts(decisions),
        "items": [
            {"id": d.id, "kind": d.person_kind, **_files(d),
             **({"about": d.about} if d.about else {}),
             **({"view": shown(d.view)} if d.view else {}), "why": d.escalation,
             "options": d.person_options, "draft": shown(job.draft_path(d.id))}
            for d in listed
        ],
        "not_listed": len(waiting) - len(listed),
    }


def settle(store: JobStore, job_id: str, decision_id: str, choice: str,
           reason: str) -> dict[str, object]:
    """Record a person's answer to one item of the queue. `next` is in the reply when edges or
    texts of a diagram wait for `decide`."""
    with store.locked(job_id):
        decision = _find(store.load(job_id), decision_id, WAITING_PERSON, "a person")
        choice, reason = _check(decision, choice, reason, decision.person_options)
        decision.person_answers(choice, reason)
        store.save_decision(job_id, decision)
        placement.publish(store, job_id)
        diagrams = publish(store, job_id)
        if decision.kind == BLOAT:
            clean(store.load(job_id))
        store.publish(job_id)
        counts = ladder_counts(store.load(job_id))
    return {"job": job_id, "settled": decision_id, **counts,
            **({"next": "decide"} if diagrams and diagrams.questions else {})}


def _queue(store: JobStore, job_id: str, kind: str, subject: str, person_kind: str,
           options: Sequence[str], why: str, **step: object) -> str:
    """Put an item into the person queue. The caller holds the lock of the job."""
    if not subject.strip():
        raise LadderError("name what the item is about")
    # A check or a correction may quote a file, and the queue is shown to the assistant.
    why = message(why)
    step = {k: [message(v) for v in value] if isinstance(value, list) else message(value)
            for k, value in step.items()}
    number = last_number(store.load(job_id).decisions) + 1
    decision = Decision.new(f"d-{number:04d}", kind, [subject], {})
    decision.step(CODE, "escalated", why=why, **step)
    decision.to_person(person_kind, options, why)
    store.save_decision(job_id, decision)
    return decision.id


def report_failed_check(store: JobStore, job_id: str, subject: str, check: str,
                        evidence: Sequence[str]) -> str:
    """Queue a check that failed on `subject`. Returns the item id."""
    why = f"the check {check!r} failed: {'; '.join(evidence)}"
    with store.locked(job_id):
        return _queue(store, job_id, "check", subject, FAILED_CHECK, [EXCLUDE, RESCAN], why,
                      check=check)


def report_card_override(store: JobStore, job_id: str, *, card: str, product: str,
                         correction: str, rationale: str, evidence: Sequence[str]) -> str:
    """Queue a change that overrides an existing card, as a draft correction of it."""
    with store.locked(job_id):
        return queue_card_override(store, job_id, card=card, product=product,
                                   correction=correction, rationale=rationale, evidence=evidence)


def queue_card_override(store: JobStore, job_id: str, *, card: str, product: str,
                        correction: str, rationale: str, evidence: Sequence[str]) -> str:
    """`report_card_override` for a caller that holds the lock of the job."""
    return _queue(store, job_id, "card", card, CARD_OVERRIDE, ["accept", "reject"],
                  f"a change overrides the card {card}", product=product,
                  correction=correction, rationale=rationale, evidence=list(evidence))
