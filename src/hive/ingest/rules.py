"""The standing disagreement rules, applied once to a job that already holds open items.

The rules act when the engine records a disagreement or a withheld question. A job that was
decided before them still holds those items, so `apply_standing_rules` settles them from the
answers that the decisions already keep. It asks neither Jev nor Claude, and it opens no file that
was withheld as credential-like. A decision that no rule matches stays where it is. A second run
changes nothing.
"""
from __future__ import annotations

from collections import Counter

from hive.ingest.bloat.clean import clean
from hive.ingest.diagram.publish import publish, unread
from hive.ingest.diagram.resolve import SECRET_WHY
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import (
    BLOAT,
    CONTENT_CHOICE,
    EDGE,
    PICTURE,
    RULE_WITHHELD_EDGE,
    RULE_WITHHELD_PICTURE,
    STANDING_RULES,
    WAITING_CLAUDE,
    WAITING_PERSON,
    WRONG,
    Decision,
)
from hive.ingest.placement import state as placement

_WITHHELD = {PICTURE: (RULE_WITHHELD_PICTURE, CONTENT_CHOICE),
             EDGE: (RULE_WITHHELD_EDGE, WRONG)}


def _settle(decision: Decision) -> bool:
    withheld = _WITHHELD.get(decision.kind)
    if withheld and decision.status == WAITING_CLAUDE and decision.escalation == SECRET_WHY:
        decision.settle_by_rule(*withheld, "not verified")
        return True
    return decision.settle_queued_disagreement()


def apply_standing_rules(store: JobStore, job_id: str, dry_run: bool = False) -> dict[str, object]:
    """Settle the open items of a job that a standing rule covers. With `dry_run`, nothing is
    written, and the summary says what a real run would do."""
    with store.locked(job_id):
        job = store.load(job_id)
        hidden = unread(job)
        settled = [d for d in job.decisions if d.id not in hidden and _settle(d)]
        if settled and not dry_run:
            for decision in settled:
                store.save_decision(job_id, decision)
            placement.publish(store, job_id)
            publish(store, job_id)
            if any(d.kind == BLOAT for d in settled):
                clean(store.load(job_id))
            store.publish(job_id)
        left = sum(1 for d in job.decisions if d.status == WAITING_PERSON and d.id not in hidden)
    counted = Counter(d.rule for d in settled)
    return {"job": job_id, "dry_run": dry_run, "settled": len(settled),
            "rules": {rule: counted[rule] for rule in STANDING_RULES},
            "left_for_person": left}
