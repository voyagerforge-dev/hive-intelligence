"""The changes that Claude writes for the placements: fill a gap, extend a card or correct it.

Claude reads the chosen card and writes the change. When Jev did not settle the placement alone,
the placement waits here with its ranked candidate cards so Claude picks the target (`<card-id>`,
`new concept` or `duplicate, skip`) and writes the change in one pass. Claude is not shown the
answer of Jev. If Jev leaned to another target, a person settles the disagreement and the change
is not recorded. A correction contradicts a card, so it goes to a person as a draft correction of
it. Claude can also dispute a place that Jev chose, and a person then settles it. A change stays
in the job: nothing writes it into the corpus.
"""
from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from hivegen.records import Library

from hiveingest import queues
from hiveingest.excerpt import bounded
from hiveingest.jobs import Job, JobStore
from hiveingest.ladder import (
    CLAUDE,
    DUPLICATE,
    JEV,
    NEW_CONCEPT,
    WAITING_PERSON,
    Decision,
    LadderError,
)
from hiveingest.local_ml import ResolvedVerifier
from hiveingest.masking import message
from hiveingest.names import shown
from hiveingest.placement import elements, split, state
from hiveingest.placement.corpus import (
    CLIENTS,
    CONCEPTS,
    PlacementError,
    corpus_record_roots,
    read_card,
)
from hiveingest.summary import LIST_LIMIT, ladder_counts
from hiveingest.verify import (
    VerificationTarget,
    discover_card_ids,
    split_frontmatter,
    verify_targets,
)

PENDING_LIMIT = 5
_SETTINGS = "placement.json"
_EXCERPT_BYTES = 4000
_TEXT_CHARS = 4000
_WITHHELD_NOTE = "it reads like it holds a credential: do not open it"


def _waiting(
    decision: Decision,
    plans_by_target: Mapping[str, split.SplitPlan] | None = None,
) -> dict[str, object]:
    excerpt = bounded(decision.placement["element"], _EXCERPT_BYTES)
    if state.needs_target(decision):
        allowed_targets = list(decision.options)
        candidates: list[dict[str, object]] = []
        for card_id, card in decision.placement["cards"].items():
            item: dict[str, object] = {
                "target": card_id,
                "card": None if card["withheld"] else shown(card["path"]),
                "holds": card["holds"],
                "missing": card["missing"],
                "allowed": state.allowed_for(decision, card_id),
            }
            if card["withheld"]:
                item["card_withheld"] = _WITHHELD_NOTE
            candidates.append(item)
        allowed = [
            kind for kind in (state.FILL, state.EXTEND, state.CORRECT)
            if any(kind in state.allowed_for(decision, t) for t in allowed_targets)
        ]
        return {
            "id": decision.id,
            "element": decision.ref,
            "needs_target": True,
            "target": None,
            "chosen_by": None,
            "holding": decision.placement["holding"],
            "why": decision.escalation,
            "allowed_targets": allowed_targets,
            "allowed": allowed,
            "candidates": candidates,
            "record": shown(decision.view),
            "excerpt": excerpt,
        }
    chosen = str(state.target(decision))
    card = decision.placement["cards"].get(chosen)
    entry: dict[str, object] = {
        "id": decision.id, "element": decision.ref, "needs_target": False, "target": chosen,
        "chosen_by": decision.actor,
        "holding": decision.placement["holding"], "allowed": state.allowed(decision),
        "record": shown(decision.view),
        "excerpt": excerpt}
    plan = (plans_by_target or {}).get(chosen)
    if plan is not None:
        entry["fan_in_exceeded"] = True
        entry["split_required"] = True
        entry["substantive_docs"] = plan.substantive_count
        entry["fan_in_cap"] = plan.max_docs
    if card is None:
        return {**entry, "card": None}
    if card["withheld"]:
        entry.update(card=None, card_withheld=_WITHHELD_NOTE)
    else:
        entry["card"] = shown(card["path"])
    return {**entry, "holds": card["holds"], "missing": card["missing"]}


def pending_changes(store: JobStore, job_id: str,
                    limit: int = PENDING_LIMIT) -> dict[str, object]:
    """The placements that wait for the change (or target and change) of Claude, a few at a time:
    the card or ranked candidate cards to read, what each holds of the element and the changes
    allowed."""
    if limit < 1:
        raise LadderError(f"the limit must be 1 or more, got {limit}")
    job = store.load(job_id)
    waiting = [d for d in state.placements(job.decisions) if state.waits_for_change(d)]
    fan_in = split.job_fan_in(store, job)
    plans_by_target = {plan.card: plan for plan in fan_in.plans}
    return {"job": job_id, "count": len(waiting),
            "changes": [_waiting(d, plans_by_target) for d in waiting[:limit]],
            "not_listed": max(0, len(waiting) - limit),
            **fan_in.report()}


def _text(decision: Decision, given: Mapping[str, object], name: str) -> str:
    value = given.get(name)
    if not isinstance(value, str) or not value.strip():
        raise LadderError(f"decision {decision.id}: give a {name}")
    # A change quotes the record, and records and later replies hold it.
    return message(value.strip())[:_TEXT_CHARS]


def _checked(job: Job,
             changes: Sequence[Mapping[str, object]]) -> list[tuple[Decision, dict[str, Any]]]:
    """Each change with its placement. All are checked before one is applied."""
    found = {d.id: d for d in state.placements(job.decisions)}
    checked: dict[str, tuple[Decision, dict[str, Any]]] = {}
    for given in changes:
        decision = found.get(str(given.get("id")))
        if decision is None or not state.waits_for_change(decision):
            raise LadderError(f"no placement {given.get('id')!r} of this job waits for a change")
        if decision.id in checked:
            raise LadderError(f"decision {decision.id} is changed twice")
        reason = _text(decision, given, "reason")
        if state.needs_target(decision):
            if "dispute" in given:
                raise LadderError(
                    f"decision {decision.id}: no target is settled yet. Give 'target' instead of "
                    "'dispute'")
            chosen = given.get("target")
            if not isinstance(chosen, str) or chosen not in decision.options:
                raise LadderError(
                    f"decision {decision.id}: {chosen!r} is not a target that it allows. Choose "
                    f"one of {', '.join(decision.options)}")
            if chosen == DUPLICATE:
                text_value = given.get("text")
                if (given.get("change") is not None
                        or (isinstance(text_value, str) and text_value.strip())):
                    raise LadderError(
                        f"decision {decision.id}: {DUPLICATE!r} takes no change or text")
                checked[decision.id] = (decision, {"target": DUPLICATE, "reason": reason})
                continue
            allowed = state.allowed_for(decision, chosen)
            kind = given.get("change")
            if kind not in allowed:
                raise LadderError(
                    f"decision {decision.id}: {kind!r} is not a change that {chosen!r} allows. "
                    f"Choose one of {', '.join(allowed)}")
            checked[decision.id] = (decision, {
                "target": chosen, "kind": kind,
                "text": _text(decision, given, "text"), "reason": reason})
            continue
        if "target" in given:
            raise LadderError(
                f"decision {decision.id}: target {decision.choice!r} is already settled. Give a "
                "change, or 'dispute' if Jev chose it")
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


def _verification_context(
    store: JobStore, job: Job
) -> tuple[Path | None, str | None, list[Library], frozenset[str]]:
    """Return `(corpus_root, client, libraries, corpus_card_ids)` for write-time verification."""
    job_lib = elements.job_library(job.ledger_path.parent)
    settings_path = store.directory / str(job.record["job"]) / _SETTINGS
    try:
        held = json.loads(settings_path.read_text(encoding="utf-8"))
        corpus_root = Path(str(held["corpus"])).expanduser().resolve()
        scope_name = str(held["scope"])
    except (OSError, ValueError, KeyError, TypeError):
        return None, None, [job_lib], frozenset()
    if not corpus_root.is_dir():
        return None, None, [job_lib], frozenset()
    is_client = (corpus_root / CLIENTS / scope_name).is_dir()
    client = scope_name if is_client else None
    libraries = [job_lib, Library(corpus_record_roots(corpus_root, client))]
    return corpus_root, client, libraries, discover_card_ids(corpus_root)


def _existing_card_front(
    decision: Decision,
    card_id: str,
    corpus_root: Path | None,
    client: str | None,
) -> dict[str, Any]:
    if card_id == NEW_CONCEPT:
        return {}
    path: Path | None = None
    card_meta = (decision.placement.get("cards") or {}).get(card_id)
    if isinstance(card_meta, Mapping) and isinstance(card_meta.get("path"), str):
        candidate = Path(card_meta["path"])
        if candidate.is_file():
            path = candidate
    if path is None and corpus_root is not None:
        relative = (
            f"{card_id}.md"
            if card_id.startswith(f"{CLIENTS}/")
            else f"{CONCEPTS}/{card_id}.md"
        )
        candidate = corpus_root / relative
        if candidate.is_file():
            path = candidate
    if path is None:
        return {}
    try:
        return dict(read_card(path, card_id, client, None).front)
    except PlacementError:
        return {}


def _merge_sources(
    existing_front: Mapping[str, Any],
    proposed_front: Mapping[str, Any],
) -> dict[str, Any]:
    merged: list[Any] = []
    seen: set[str] = set()
    for front in (existing_front, proposed_front):
        sources = front.get("sources")
        if sources is None:
            continue
        items = sources if isinstance(sources, list) else [sources]
        for item in items:
            key = json.dumps(item, sort_keys=True, default=str)
            if key not in seen:
                seen.add(key)
                merged.append(item)
    return {"sources": merged} if merged else {}


def _commit_target(decision: Decision, given: Mapping[str, Any]) -> str | None:
    """Return the card target that `given` would commit prose to, or None if no prose commits."""
    if "dispute" in given:
        return None
    if "target" not in given:
        chosen = state.target(decision)
        return None if chosen in (None, DUPLICATE) else str(chosen)
    if given["target"] == DUPLICATE:
        return None
    preview = copy.deepcopy(decision)
    preview.claude_answers(str(given["target"]), str(given["reason"]))
    state.check_duplicate(preview)
    chosen = state.target(preview)
    return None if chosen in (None, DUPLICATE) else str(chosen)


def _verify_proposed_changes(
    store: JobStore,
    job: Job,
    checked: Sequence[tuple[Decision, dict[str, Any]]],
    *,
    resolved_verifier: ResolvedVerifier | None,
    verifier_mode: str,
) -> dict[str, Any]:
    corpus_root, client, libraries, corpus_card_ids = _verification_context(store, job)
    extra_card_ids: set[str] = set()
    targets: list[VerificationTarget] = []
    for decision, given in checked:
        card_id = _commit_target(decision, given)
        if card_id is None:
            continue
        extra_card_ids.update((decision.placement.get("cards") or {}).keys())
        proposed_front, proposed_body = split_frontmatter(str(given["text"]))
        existing_front = _existing_card_front(decision, card_id, corpus_root, client)
        merged_front = _merge_sources(existing_front, proposed_front)
        targets.append(
            VerificationTarget(
                card_id=card_id,
                body=proposed_body,
                front=merged_front,
                libraries=libraries,
                extra_refs=(decision.ref,),
                decision_id=decision.id,
            )
        )
    return verify_targets(
        targets,
        all_card_ids=corpus_card_ids | extra_card_ids,
        resolved_verifier=resolved_verifier,
        verifier_mode=verifier_mode,
    )


def write_changes(
    store: JobStore,
    job_id: str,
    changes: Sequence[Mapping[str, object]],
    *,
    resolved_verifier: ResolvedVerifier | None = None,
    verifier_mode: str = "auto",
) -> dict[str, object]:
    """Take the changes that Claude wrote.

    For a settled placement: an `id`, a `change`, its `text` and a `reason`; or, for a place that
    Jev chose, an `id`, a `dispute` with another place and a `reason`. For a placement with
    `needs_target: true`: an `id`, the chosen `target` (`<card-id>`, `new concept` or
    `duplicate, skip`), its `reason`, and (except for `duplicate, skip`) a `change` and `text`.
    If Jev leaned to another target, or a `duplicate, skip` fails its check, a person settles it,
    no change is recorded and the item counts as `disputed`.

    Before committing any card text, runs the same verification checks `verify-cards` uses on the
    proposed text and its cited records. Any blocking `exact_id_missing` or blocking
    `nli_contradiction` refuses the entire write (`blocked: True`, zero changes applied) and
    returns the findings. Warnings (`partial_sources`, `dropped_caveat`, `enum_default_check`,
    `nli_not_entailed`, `unresolved_citation`) do not block and are returned with the result. One
    bad change applies none.
    """
    with store.locked(job_id):
        job = store.load(job_id)
        checked = _checked(job, changes)
        verification = _verify_proposed_changes(
            store,
            job,
            checked,
            resolved_verifier=resolved_verifier,
            verifier_mode=verifier_mode,
        )
        blocked = verification["blocking_count"] > 0
        written = skipped = disputed = 0
        if not blocked:
            for decision, given in checked:
                if "dispute" in given:
                    decision.claude_disputes(str(given["dispute"]), given["reason"])
                    disputed += 1
                else:
                    if "target" in given:
                        decision.claude_answers(str(given["target"]), given["reason"])
                        state.check_duplicate(decision)
                        disputed += decision.status == WAITING_PERSON
                    if state.target(decision) == DUPLICATE:
                        skipped += 1
                    elif state.target(decision) is not None:
                        record = {"kind": given["kind"], "text": given["text"],
                                  "reason": given["reason"]}
                        decision.step(CLAUDE, "wrote", answer=given["kind"], why=given["reason"])
                        decision.placement["change"] = record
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
    return {
        "job": job_id,
        "blocked": blocked,
        "written": written,
        "skipped": skipped,
        "disputed": disputed,
        "verifier": verification["verifier"],
        "verifier_mode": verification["verifier_mode"],
        "verifier_note": verification["verifier_note"],
        "blocking_count": verification["blocking_count"],
        "warning_count": verification["warning_count"],
        "counts_by_kind": verification["counts_by_kind"],
        "findings": verification["findings"],
        "outcomes": state.counts(found)["outcomes"],
        "changes_waiting": sum(1 for d in found if state.waits_for_change(d)),
        **split.job_fan_in(store, job).report(),
        **state.unplaced_summary(job, limit=LIST_LIMIT),
        **ladder_counts(job),
    }
