"""`place_record`: where each element of a record belongs in a corpus.

Code finds the candidate cards. Jev picks one of them, `new concept` or `duplicate, skip`, with
one Choice question for each element, and the ladder reads its answer against the floors. What Jev
does not settle alone goes directly to the card-writing step (`pending_changes` / `write_changes`)
with ranked candidate cards, so no separate pre-writing turn is needed. Only the masked element
and the title, description and bounded masked body excerpt of each non-withheld candidate card go
into a question. An element that reads like it holds a credential goes to a person, and no model
sees it.

A job places against one corpus and one scope. Each element is placed once in a job.
"""
from __future__ import annotations

import html
import json
import math
import re
from collections.abc import Callable, Iterator, Sequence
from functools import cache
from pathlib import Path
from typing import Any

from markdown_it import MarkdownIt

from hive.apispec import mask
from hive.gen.systemone import SystemOne, SystemOnePermanent, json_bytes
from hive.ingest import fingerprints, masking
from hive.ingest.credentials import holds_credentials
from hive.ingest.excerpt import bounded
from hive.ingest.jobs import Job, JobStore
from hive.ingest.ladder import (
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
from hive.ingest.names import shown
from hive.ingest.placement import elements, identifiers, split, state
from hive.ingest.placement.candidates import Candidate, Index
from hive.ingest.placement.corpus import Card, Corpus, PlacementError, Scope
from hive.ingest.reference import ReferenceIndex, load_reference
from hive.ingest.summary import LIST_LIMIT, queue_counts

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
# Dedicated byte budget for placement questions (element plus bounded masked candidate card bodies).
PLACEMENT_STATE_BYTES = 48_000
# How much of an element and of a card goes into a question.
_CELLS, _CELL_CHARS, _TEXT_CHARS, _TITLE_CHARS, _ABOUT_CHARS, _NAMES = 40, 300, 1500, 160, 240, 12
_BODY_CHARS = 4_000
_MIN_PARTIAL_LINE = 80
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s+\S")
# What Markdown puts before a line that is nested in a quote or a list.
_NESTING = re.compile(r"^(?:\s|>|(?:[-*+]|\d{1,9}[.)])(?=\s))*")
_FENCE = re.compile(r"```|~~~")
# A line of an indented code block, also in a quote. A nested list item is not one.
_CODE_INDENT = re.compile(r"(?:[ \t]*>[ \t]?)*(?: {4}|\t)(?![ \t]*(?:[-*+]|\d{1,9}[.)])\s)")
# The arguments of a call in code. They are not cells of a row.
_ARGUMENTS = re.compile(r"(?<=\w)\([^()]*\)")
_DELIMITER = re.compile(r"[,;\t]")
_HTML_TABLE = re.compile(r"(?i)<table\b")
_HTML_ROW = re.compile(r"(?i)<tr\b")
_HTML_CELL = re.compile(
    r"(?is)<t[hd]\b[^>]*>(.*?)(?=</t[hd]\b|<t[hd]\b|</tr\b|</table\b|\Z)")
_TAG = re.compile(r"<[^>]*>")
# Finds the code blocks of a card body. Without HTML blocks, a fence inside an HTML tag counts too.
_MARKDOWN = MarkdownIt("commonmark").enable("table").disable("html_block")


def _delimited(code: list[str]) -> list[list[str]]:
    """The rows that the lines of a code block hold, with delimiters between their cells."""
    text = "\n".join(code)
    while (shorter := _ARGUMENTS.sub("", text)) != text:
        text = shorter
    return [fields for line in text.split("\n")
            if len(fields := _DELIMITER.split(line.strip())) > 1]


def _tables(text: str) -> Iterator[list[list[str]]]:
    """The tables of a card as rows of cells: Markdown pipe tables, HTML tables and the
    delimiter-separated lines of code blocks, also of a block nested in a quote or a list."""
    piped: list[list[str]] = []
    code: list[str] = []
    fenced = False
    # The fence at the end closes the last table, also in a block that nothing closed.
    for raw in [*text.split("\n"), "```"]:
        line = _NESTING.sub("", raw).rstrip()
        fence = bool(_FENCE.match(line))
        fenced ^= fence
        row = line.strip("|").split("|") if "|" in line else []
        if not row and piped:
            yield piped
            piped = []
        if row:
            piped.append(row)
        # A code block is one table, also when its rows differ in width. A delimited line on
        # its own is one only as a name and its value.
        if fence or (line and not fenced and not _CODE_INDENT.match(raw)):
            rows = _delimited(code)
            if len(rows) > 1 or [len(r) for r in rows] == [2]:
                yield rows
            code = []
        elif line:
            code.append(line)
    for markup in _HTML_TABLE.split(text):
        rows = [[html.unescape(_TAG.sub("", cell)) for cell in _HTML_CELL.findall(row)]
                for row in _HTML_ROW.split(markup)]
        yield [row for row in rows if row]


def _labels_credential(rows: list[list[str]]) -> bool:
    """Whether a cell of a table labels a credential: its value stands in another cell."""
    rows = [[cell.strip(" \t\r\n*_`\"'") for cell in row] for row in rows]
    for number, row in enumerate(rows):
        for column, cell in enumerate(row):
            if not (holds_credentials([cell]) or mask.names_secrets(cell)):
                continue
            if not mask.screen_token(cell):
                return True
            beside = row[column + 1:column + 2]
            below = [r[column] for r in rows[number + 1:] if column < len(r)]
            if any(mask.find(f"{cell}: {value}") for value in [*beside, *below]):
                return True
    return False


def withheld(card: Card) -> bool:
    """Whether a card reads like it holds a credential, so that no model is sent to it."""
    return (holds_credentials(card.text.split("\n"))
            or any(map(_labels_credential, _tables(card.text))))


def _line(text: str, limit: int) -> str:
    """A line of a card as it may go into a question: nothing, if it reads like a credential."""
    return "" if holds_credentials([text]) else masking.message(text)[:limit]


def _outside_code(body: str) -> list[str]:
    """The lines of a card body that stand outside its fenced and indented code blocks.

    A login in code can have a shape that no credential rule knows, so no code goes to a model.
    """
    text = re.sub(r"\r\n?", "\n", body)
    code = {number for token in _MARKDOWN.parse(text)
            if token.type in ("fence", "code_block") and token.map
            for number in range(token.map[0], token.map[1])}
    return "\n".join(line for number, line in enumerate(text.split("\n"))
                     if number not in code).splitlines()


def _body_excerpt(card: Card, item: elements.Item, limit: int = _BODY_CHARS) -> str:
    """Bounded masked excerpt of a non-withheld card body.

    Never returns text for a credential-like card, and no text of a code block. Prioritizes lines
    holding the element's technical names (with their section headings), then remaining headings,
    then leading body prose. The excerpt keeps the original reading order.
    """
    if withheld(card) or limit <= 0 or not card.body.strip():
        return ""
    raw_lines = [line for line in _outside_code(card.body) if not holds_credentials([line])]
    if not raw_lines:
        return ""
    masked_lines, _ = masking.lines(raw_lines)
    kept = [
        line.strip()
        for line in masked_lines
        if line.strip() and not holds_credentials([line])
    ]
    if not kept:
        return ""

    wanted = {name.casefold() for name in item.names}
    # Where a name stands in a line, also as Markdown writes it: `VENDORS\\_IN\\_Q`.
    spellings = "|".join(re.escape(name).replace("_", r"\\?_") for name in wanted)
    named = re.compile(rf"(?<!\w)(?:{spellings})(?!\w)", re.IGNORECASE)
    is_heading: list[bool] = []
    nearest_heading: list[int | None] = []
    has_name: list[bool] = []
    current_heading: int | None = None
    for idx, line in enumerate(kept):
        heading = bool(_HEADING.match(line))
        is_heading.append(heading)
        if heading:
            current_heading = idx
            nearest_heading.append(None)
        else:
            nearest_heading.append(current_heading)
        has_name.append(bool(wanted and (wanted & identifiers.words(line))))

    selected: dict[int, str] = {}
    used = 0

    def add(pos: int) -> bool:
        nonlocal used
        if pos in selected:
            return True
        line = kept[pos]
        sep = 1 if selected else 0
        avail = limit - used - sep
        if avail <= 0:
            return False
        if len(line) <= avail:
            selected[pos] = line
            used += sep + len(line)
            return True
        if avail >= _MIN_PARTIAL_LINE:
            # A line too long for the room is cut around its first technical name.
            found = named.search(line) if has_name[pos] else None
            start = 0 if found is None else max(
                0, min(found.start() - (avail - len(found.group())) // 2, len(line) - avail))
            clipped = line[start:start + avail].strip()
            if clipped:
                selected[pos] = clipped
                used += sep + len(clipped)
                return True
        return False

    for pos, matched in enumerate(has_name):
        if matched:
            parent = nearest_heading[pos]
            if parent is not None:
                add(parent)
            add(pos)
    for pos, heading in enumerate(is_heading):
        if heading:
            add(pos)
    for pos in range(len(kept)):
        if not add(pos) and limit - used < _MIN_PARTIAL_LINE:
            break

    if not selected:
        return ""
    excerpt = "\n".join(selected[pos] for pos in sorted(selected))
    excerpt = masking.message(excerpt)[:limit].strip()
    if not excerpt or holds_credentials(excerpt.splitlines()):
        return ""
    return excerpt


def _element(item: elements.Item) -> dict:
    held: dict = {"record": item.record, "section": item.section, "kind": item.type}
    if item.fields:
        held["fields"] = {k: v[:_CELL_CHARS] for k, v in list(item.fields.items())[:_CELLS]}
    else:
        held["text"] = item.text[:_TEXT_CHARS]
    return held


def _cards(found: list[Candidate], item: elements.Item,
           body_chars: int) -> list[dict[str, object]]:
    entries: list[dict[str, object]] = []
    for candidate in found:
        card = candidate.card
        entry: dict[str, object] = {
            "card": card.id,
            "title": _line(card.title, _TITLE_CHARS),
            "description": _line(card.description, _ABOUT_CHARS),
            "shares": candidate.shares[:_NAMES],
            "cites": candidate.cites,
        }
        if candidate.codes:
            entry["codes"] = list(candidate.codes)
        excerpt = _body_excerpt(card, item, body_chars)
        if excerpt:
            entry["body"] = excerpt
        entries.append(entry)
    return entries


def _question(element: dict | None, found: list[Candidate],
              item: elements.Item) -> dict[str, Any]:
    """The state of a placement question. If it is over its budget, the body excerpts get a
    shorter limit, so that their lines of least priority go first."""
    limit = _BODY_CHARS
    while True:
        cards = _cards(found, item, limit)
        question = {"task": TASK, "element": element, "cards": cards}
        excess = json_bytes(question) - PLACEMENT_STATE_BYTES
        if excess <= 0 or limit <= 0:
            return bounded(question, PLACEMENT_STATE_BYTES)
        longest = max((len(str(card.get("body", ""))) for card in cards), default=0)
        limit = max(0, longest - math.ceil(excess / max(1, len(cards))))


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
    return decision, _question(decision.placement["element"], found, item)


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
        if match is not None:
            decision.settle_from_reference(match)
            state.check_duplicate(decision)
            return
    decision.step(CODE, "escalated", why=f"{len(cards)} candidate card(s)")
    decision.ask_jev(jev(), question, INSTRUCTIONS, floors, model=model)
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
             run: dict[str, int],
             split_plans: Sequence[split.SplitPlan] = ()) -> dict[str, object]:
    found = {d.ref: d for d in state.placements(job.decisions)}
    here = [found[i] for i in ids]
    return {
        "job": job.record["job"],
        "elements": len(here),
        "placed_before": before,
        **state.counts(here),
        "waiting_for_card_writer": sum(1 for d in here if state.needs_target(d)),
        "changes_waiting": sum(1 for d in here if state.waits_for_change(d)),
        **state.unplaced_summary(job, limit=LIST_LIMIT),
        "fan_in_cap": split.DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD,
        "fan_in_exceeded": bool(split_plans),
        "split_plans": [plan.to_dict() for plan in split_plans],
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
        loaded = store.load(job_id)
        plans = split.evaluate_job_fan_in(
            loaded, chosen, libraries,
            cards_by_id={card.id: card for card in index.cards},
        )
        return _summary(store, loaded, [i.id for i in found],
                        sum(1 for i in found if i.id in placed), run_info, plans)
