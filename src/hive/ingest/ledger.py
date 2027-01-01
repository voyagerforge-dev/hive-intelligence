"""The ledgers: one entry for every file of the folder, and one for every element of a record."""
from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence

from hive.ingest.ladder import ACTORS, CODE
from hive.ingest.names import shown
from hive.ingest.registry import AMBIGUOUS, CATCH_ALL, CLAIMED, EXCLUDED, STATES, UNHANDLED

Entry = dict[str, object]

RECORDED, LEFT_OUT, GAP = "recorded", "left out", "gap"
ELEMENT_STATES = (RECORDED, LEFT_OUT, GAP)
# The rule of an entry that is left out because it is on the furniture layer of the reader.
FURNITURE = "furniture"
# The kind of the element that lists a secret value which a record masks.
MASKED = "masked value"


def failed_entry(entry: Mapping[str, object], handler: str, reason: str) -> Entry:
    """The entry of a file that `handler` failed to extract: the catch-all holds it."""
    return {**entry, "state": UNHANDLED, "handler": CATCH_ALL, "failed_handler": handler,
            "reason": f"{handler} extraction failed: {reason}"[:500], "decided_by": CODE}


class LedgerGateError(RuntimeError):
    """The ledger does not account for the folder. Nothing built on it can be trusted."""


def verify(entries: Sequence[Mapping[str, object]], folder_files: int) -> None:
    """The hard gate: one entry per file, one state per entry, an actor for each decided state,
    and counts that add up."""
    problems: list[str] = []
    paths = Counter(str(e.get("path")) for e in entries)
    problems += [f"{path}: listed twice" for path, n in paths.items() if n > 1]
    for entry in entries:
        path, state, handler = entry.get("path"), entry.get("state"), entry.get("handler")
        if state not in STATES:
            problems.append(f"{path}: no known state ({state!r})")
        elif state == CLAIMED and (not handler or handler == CATCH_ALL):
            problems.append(f"{path}: claimed with no handler")
        elif state == AMBIGUOUS and not entry.get("candidates"):
            problems.append(f"{path}: ambiguous with no candidate handler")
        elif state == UNHANDLED and (handler != CATCH_ALL or not entry.get("reason")):
            problems.append(f"{path}: unhandled without the catch-all handler and a reason")
        elif state == EXCLUDED and (handler or not entry.get("reason")):
            problems.append(f"{path}: excluded with a handler or without a reason")
        actor = entry.get("decided_by")
        if state == AMBIGUOUS and actor is not None:
            problems.append(f"{path}: ambiguous, yet {actor!r} is named as having decided it")
        elif state in STATES and state != AMBIGUOUS and actor not in ACTORS:
            problems.append(f"{path}: decided by no known actor ({actor!r})")
    counted = sum(1 for e in entries if e.get("state") in STATES)
    if len(entries) != folder_files or counted != folder_files:
        problems.append(
            f"count mismatch: the folder holds {folder_files} files, the ledger has "
            f"{len(entries)} entries and {counted} of them have a state")
    if problems:
        raise LedgerGateError(gate_message(problems))


def verify_elements(elements: Sequence[Mapping[str, object]]) -> None:
    """The hard gate of a record: every element has an id of its own and a state."""
    ids = Counter(str(e.get("id")) for e in elements)
    problems = [f"{i}: listed twice" for i, n in ids.items() if n > 1]
    for element in elements:
        name, state = element.get("id"), element.get("state")
        if state not in ELEMENT_STATES:
            problems.append(f"{name}: no known state ({state!r})")
        elif state == LEFT_OUT and not (element.get("reason") and element.get("actor")):
            problems.append(f"{name}: left out without a reason and an actor")
        elif state == GAP and not element.get("reason"):
            problems.append(f"{name}: gap without a reason")
    if problems:
        raise LedgerGateError(gate_message(problems, "element"))


def gate_message(problems: Sequence[str], kind: str = "file") -> str:
    listed = "\n  ".join(shown(p) for p in problems[:20])
    more = f"\n  and {len(problems) - 20} more" if len(problems) > 20 else ""
    return f"the {kind} ledger does not add up:\n  {listed}{more}"
