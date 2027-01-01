"""A person's item as a draft card: a correction when it overrides a card, else a note.

The shapes are the corpus's own (`hive.gen.corrections`, `hive.gen.memory`), so a reviewer meets a
form they know. `status: draft` keeps a copy that reaches a corpus inert. The project and product
fields stay empty: whoever files the draft names them.
"""
from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime

from hive.gen.corrections import record_to_correction
from hive.gen.memory import record_to_memory
from hive.ingest.ladder import (
    CARD_OVERRIDE,
    CLAUDE,
    DISAGREEMENT,
    FAILED_CHECK,
    HANDLER,
    HEADER_ROW,
    JEV,
    PLACEMENT,
    TITLE_ROW,
    UNHANDLED_FILE,
    Decision,
)
from hive.ingest.names import shown

_FILES = 10


def _line(value: object) -> str:
    """One printable line. A file name must not open a heading in the card."""
    return " ".join(shown(value).split())


def _sentence(value: object) -> str:
    line = _line(value)
    return line[:1].upper() + line[1:]


def _bullets(lines: Iterable[str]) -> str:
    return "\n".join(f"- {line}" for line in lines)


def _evidence(decision: Decision) -> list[str]:
    lines = []
    for step in decision.steps:
        parts = [f"{step['actor']} {step['outcome']}"]
        if "answer" in step:
            parts.append(f"answer {step['answer']}")
        parts.append(_line(step.get("why", "")))
        lines.append(": ".join([parts[0], ", ".join(p for p in parts[1:] if p)]))
    return lines


def _answers(decision: Decision) -> list[str]:
    lines = []
    side = next((s for s in reversed(decision.steps) if s["actor"] == JEV
                 and s["outcome"] in ("leaned", "decided")), None)
    if side:
        probability = side["probabilities"][side["answer"]]
        lines.append(f"Jev: {side['answer']} (probability {probability:.2f})")
    claude = next((s for s in reversed(decision.steps) if s["actor"] == CLAUDE), None)
    if claude:
        lines.append(f"Claude: {claude['answer']} ({_line(claude['why'])})")
    return lines


def _title(decision: Decision) -> str:
    name = _line(decision.subjects[0]).rsplit("/", 1)[-1]
    placed = name
    if decision.kind == PLACEMENT:
        # A record gives many placements, so the file name alone does not tell them apart.
        placed = f"the place of {_line(decision.ref).rsplit('#', 1)[-1]} of {name}"
    if decision.kind == HANDLER:
        unhandled = (
            "Needs a handler decision for"
            if decision.options and decision.choice is None
            else "No handler takes"
        )
    elif decision.kind in (HEADER_ROW, TITLE_ROW) and decision.excerpt is not None:
        unhandled = "Needs a sheet decision for"
    else:
        unhandled = "No model may see a question about"
    title = {
        DISAGREEMENT: f"Jev and Claude disagree on {placed}",
        FAILED_CHECK: f"A check failed for {placed}",
        CARD_OVERRIDE: f"A change overrides the card {name}",
        UNHANDLED_FILE: f"{unhandled} {name}",
    }[str(decision.person_kind)]
    return title[:240]


def draft_card(job_id: str, decision: Decision) -> str:
    title, why = _title(decision), _sentence(decision.escalation)
    files = [f"File: `{_line(s)}`" for s in decision.subjects[:_FILES]]
    if decision.about:
        files.insert(0, f"About: {_line(decision.about)}")
    if decision.view:
        shows = "Record" if decision.kind == PLACEMENT else "Picture"
        files.append(f"{shows}: `{_line(decision.view)}`")
    if len(decision.subjects) > _FILES:
        files.append(f"and {len(decision.subjects) - _FILES} more files with the same content")
    if decision.elements:
        files += [f"Element: `{_line(e)}`" for e in decision.elements[:_FILES]]
    if len(decision.elements) > _FILES:
        files.append(f"and {len(decision.elements) - _FILES} more elements with the same passage")
    answer = (
        f"Answer with one of: {', '.join(decision.person_options)}. Record the answer with "
        f"`hive ingest settle {job_id} {decision.id} <answer> --reason \"<why>\"`.")
    common = {"title": title, "description": why[:1000], "status": "draft",
              "tags": ["ingest", str(decision.person_kind)],
              "timestamp": datetime.now(UTC).isoformat(timespec="seconds")}
    if decision.person_kind == CARD_OVERRIDE:
        change = decision.steps[-1]
        return record_to_correction({
            **common, "corrects": decision.subjects[0], "product": change["product"],
            "correction": change["correction"],
            "rationale": f"{change['rationale']}\n\n{_bullets(change['evidence'])}\n\n{answer}",
        })
    return record_to_memory({
        **common, "client": "", "product": "",
        "memory": "\n\n".join(filter(None, [
            why + ".", _bullets(files + _answers(decision)), answer])),
        "context": _bullets(_evidence(decision)),
    })
