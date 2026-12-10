"""`place_record`: where each element of a record belongs in a corpus.

Code finds the candidate cards. Jev picks one of them, `new concept` or `duplicate, skip`, with
one Choice question for each element, and the ladder reads its answer against the floors. Claude
takes what Jev does not settle. Only the masked element and the title and description of each
candidate card go into a question. An element that reads like it holds a credential goes to a
person, and no model sees it.

A job places against one corpus and one scope. Each element is placed once in a job.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from functools import cache
from pathlib import Path

from hivegen.systemone import SystemOne, SystemOnePermanent

from hiveingest import fingerprints, masking
from hiveingest.credentials import holds_credentials
from hiveingest.excerpt import STATE_BYTES, bounded
from hiveingest.jobs import Job, JobStore
from hiveingest.ladder import (
    CODE,
    DUPLICATE,
    EXCLUDE,
    FAILED_CHECK,
    JEV,
    MODEL,
    NEW_CONCEPT,
    Decision,
    LadderStopped,
    Thresholds,
    last_number,
    resolve_floors,
)
from hiveingest.names import shown
from hiveingest.placement import elements, identifiers, state
from hiveingest.placement.candidates import Candidate, Index
from hiveingest.placement.corpus import Card, Corpus, PlacementError, Scope
from hiveingest.reference import ReferenceIndex, load_reference
from hiveingest.summary import LIST_LIMIT, queue_counts

_SETTINGS = "placement.json"
TASK = ("An element of a record that an ingest run read from a source file, and the cards that "
        "may be its place.")
INSTRUCTIONS = (
    "Where does the element in `element` belong? Choose the card of `cards` that is about the same "
    "subject, so that what the element says is added to it or corrects it. Choose 'new concept' "
    "if no card is about its subject. Choose 'duplicate, skip' only if a card already says "
    "everything that the element says.")
_NEW = "None of the cards is about its subject: it needs a card of its own."
_SKIP = "A card already says everything that the element says: nothing is to be written."
# How much of an element and of a card goes into a question.
_CELLS, _CELL_CHARS, _TEXT_CHARS, _TITLE_CHARS, _ABOUT_CHARS, _NAMES = 40, 300, 1500, 160, 240, 12


def withheld(card: Card) -> bool:
    """Whether a card reads like it holds a credential, so that no model is sent to it."""
    return holds_credentials(card.text.split("\n"))


def _line(text: str, limit: int) -> str:
    """A line of a card as it may go into a question: nothing, if it reads like a credential."""
    return "" if holds_credentials([text]) else masking.message(text)[:limit]


def _element(item: elements.Item) -> dict:
    held: dict = {"record": item.record, "section": item.section, "kind": item.type}
    if item.fields:
        held["fields"] = {k: v[:_CELL_CHARS] for k, v in list(item.fields.items())[:_CELLS]}
    else:
        held["text"] = item.text[:_TEXT_CHARS]
    return held


def _cards(found: list[Candidate]) -> list[dict]:
    return [{"card": c.card.id, "title": _line(c.card.title, _TITLE_CHARS),
             "description": _line(c.card.description, _ABOUT_CHARS),
             "shares": c.shares[:_NAMES], "cites": c.cites} for c in found]


def _holding_of(item: elements.Item, card: Card) -> tuple[list[str], list[str]]:
    """(what the card holds of an element, what it does not): the columns of a row that hold a
    name, or the names of a text."""
    parts = ({k: identifiers.names([v]) for k, v in item.fields.items()} if item.fields
             else {n: [n] for n in item.names})
    named = {k: v for k, v in parts.items() if v}
    held = [k for k, v in named.items() if all(n.casefold() in card.words for n in v)]
    return held, [k for k in named if k not in held]


def _decision(number: int, item: elements.Item, scope: Scope,
              index: Index) -> tuple[Decision, dict]:
    """A new placement of an element, and the question about it for Jev."""
    found = [] if item.credential else index.candidates(item)
    options = {c.card.id: f"The card '{_line(c.card.title, _TITLE_CHARS)}'. "
                          f"{_line(c.card.description, _ABOUT_CHARS)}".strip() for c in found}
    options |= {NEW_CONCEPT: _NEW, DUPLICATE: _SKIP}
    decision = Decision.new(f"d-{number:04d}", state.PLACEMENT, [item.source], options)
    decision.ref, decision.elements, decision.view = item.id, [item.id], item.view
    cards = {}
    for candidate in found:
        held, missing = _holding_of(item, candidate.card)
        cards[candidate.card.id] = {
            "path": str(candidate.card.path), "withheld": withheld(candidate.card),
            "product": candidate.card.front.get("product") or candidate.card.product or "",
            "open_question": candidate.card.open_question, "holds": held, "missing": missing}
    decision.placement = {
        "scope": scope.name, "holding": index.holding(item), "missing": index.missing(item),
        "cards": cards, "element": None if item.credential else _element(item)}
    if decision.placement["element"] is not None:
        decision.fingerprints = fingerprints.placement_fingerprints(
            scope.name, list(decision.options), decision.placement["element"])
    question = {"task": TASK, "element": decision.placement["element"], "cards": _cards(found)}
    return decision, question


def _climb(decision: Decision, question: dict, credential: bool, jev: Callable[[], SystemOne],
           floors: Thresholds, model: str,
           reference: ReferenceIndex | None = None) -> None:
    """Take a new placement as far up the ladder as this run can."""
    if credential:
        why = "the element reads like it holds a credential: not sent to a model"
        decision.step(CODE, "escalated", why=why, check="credential")
        decision.to_person(FAILED_CHECK, [EXCLUDE], why)
        return
    cards = decision.placement["cards"]
    if not cards:
        why = "no card of the scope cites its record or shares a name or a word with it"
        decision.step(CODE, "decided", answer=NEW_CONCEPT, why=why)
        decision.decide(CODE, NEW_CONCEPT, why)
        return
    if reference is not None and decision.fingerprints:
        match = reference.lookup(
            state.PLACEMENT, decision.fingerprints, allowed_choices=set(decision.options))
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
            state.check_duplicate(decision)
            return
    decision.step(CODE, "escalated", why=f"{len(cards)} candidate card(s)")
    decision.ask_jev(jev(), bounded(question, STATE_BYTES), INSTRUCTIONS, floors, model=model)
    state.check_duplicate(decision)


def _settings(store: JobStore, job_id: str, corpus: Corpus, scope: Scope) -> dict[str, str]:
    """The corpus and scope of the placements of a job. Refuses a second pair."""
    wanted = {"corpus": str(corpus.root), "scope": scope.name}
    path = store.directory / job_id / _SETTINGS
    if path.is_file():
        held = json.loads(path.read_text(encoding="utf-8"))
        if held != wanted:
            raise PlacementError(
                f"job {job_id} places against the corpus {shown(held['corpus'])} in the scope "
                f"{held['scope']!r}. One job places against one corpus and one scope: scan the "
                "folder into a new job for another")
    return wanted


def _own_scope(item: elements.Item, corpus: Corpus, scope: Scope) -> None:
    """Refuse to place the record of a client outside that client."""
    namespace = item.record.split("/")[0]
    if namespace in corpus.clients and namespace != scope.name:
        raise PlacementError(
            f"{item.id} is a record of the client {namespace!r}. Place it in the scope "
            f"{namespace!r}, so that its content stays with that client")


def _summary(store: JobStore, job: Job, ids: list[str], before: int,
             run: dict[str, int]) -> dict[str, object]:
    found = {d.ref: d for d in state.placements(job.decisions)}
    here = [found[i] for i in ids]
    return {
        "job": job.record["job"],
        "elements": len(here),
        "placed_before": before,
        **state.counts(here),
        "waiting_for_claude": sum(1 for d in here if d.status == "waiting-claude"),
        "changes_waiting": sum(1 for d in here if state.waits_for_change(d)),
        "person_queue": queue_counts(job.decisions),
        "run": run,
        "listed": [{"element": d.ref, "id": d.id, "holding": d.placement["holding"],
                    "target": state.target(d), "actor": d.actor, "outcome": state.outcome(d)}
                   for d in here[:LIST_LIMIT]],
        "not_listed": max(0, len(here) - LIST_LIMIT),
        "ledger": shown(store.directory / str(job.record["job"]) / state.LEDGER),
    }


def place_record(store: JobStore, job_id: str, corpus: str, scope: str, ids: list[str],
                 jev: Callable[[], SystemOne],
                 floors: Thresholds | None = None,
                 *, model: str = MODEL,
                 reference: str | Path | ReferenceIndex | None = None) -> dict[str, object]:
    """Place elements of records in a corpus: see the module.

    `scope` is a client or a product of the corpus. `ids` are the ids of rows, sections, figures,
    tables or sheets, of a record of the job or of the corpus. Every id is read before a question
    is asked. `jev` is called only when a question first needs Jev. The corpus is only read.
    """
    placement_floors = resolve_floors(state.PLACEMENT, model, floors)
    ref_index = load_reference(reference)
    connected = cache(jev)
    held = Corpus(corpus)
    chosen = held.scope(scope)
    with store.locked(job_id):
        job = store.load(job_id)
        settings = _settings(store, job_id, held, chosen)
        libraries = [elements.job_library(job.ledger_path.parent),
                     held.library(chosen.name if chosen.client else None)]
        found = elements.items(libraries, ids)
        for item in found:
            _own_scope(item, held, chosen)
        index = Index(held.cards_of(chosen))
        if not index.cards:
            raise PlacementError(f"the corpus holds no card of the scope {chosen.name!r}")
        (store.directory / job_id / _SETTINGS).write_text(json.dumps(settings), encoding="utf-8")
        placed = {d.ref for d in state.placements(job.decisions)}
        number = last_number(job.decisions)
        asked = transient = reused = 0
        try:
            for item in found:
                if item.id in placed:
                    continue
                number += 1
                decision, question = _decision(number, item, chosen, index)
                try:
                    _climb(decision, question, item.credential, connected,
                           placement_floors, model, ref_index)
                except SystemOnePermanent as error:
                    raise LadderStopped(
                        f"Jev refused the question about {item.id}: {error}. This is a permanent "
                        "error, so the run stopped. The placements made before it are saved. "
                        "Correct the Hive Jev key or the request, then place again."
                    ) from None
                last = next(
                    (s for s in reversed(decision.steps)
                     if s["actor"] == JEV and s.get("outcome") != "reused"),
                    None,
                )
                asked += last is not None
                transient += bool(last and last.get("transient"))
                reused += any(s.get("outcome") == "reused" for s in decision.steps)
                store.save_decision(job_id, decision)
        finally:
            state.publish(store, job_id)
        run_info: dict[str, int] = {"jev_asked": asked, "jev_transient_errors": transient}
        if ref_index is not None:
            run_info["reused"] = reused
        return _summary(store, store.load(job_id), [i.id for i in found],
                        sum(1 for i in found if i.id in placed), run_info)
