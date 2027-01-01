"""The run summary: ids, counts and short lists, with the unhandled files first.

It is what an assistant reads, so it stays small however large the folder is. The whole
ledger stays on disk, and the summary says where.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Sequence

from hive.ingest import ladder, ledger
from hive.ingest.bloat.clean import counts as bloat_counts
from hive.ingest.dedup import DEFAULT_THRESHOLD
from hive.ingest.diagram.publish import current
from hive.ingest.diagram.resolve import edge_counts, picture_counts
from hive.ingest.jobs import Job, JobStore
from hive.ingest.names import shown
from hive.ingest.placement import state as placement
from hive.ingest.records import KINDS, Records
from hive.ingest.registry import (
    AMBIGUOUS,
    CLAIMED,
    STATES,
    UNHANDLED,
    credential_kind,
    is_credential,
)
from hive.ingest.selection import SHEET_HANDLERS, extractable, sheet_extractable
from hive.ingest.sheets.guard import table_guard_summary

# How many files a group names. The counts are always complete.
LIST_LIMIT = 10


def _short(rows: Sequence[dict[str, object]]) -> dict[str, object]:
    return {"files": list(rows[:LIST_LIMIT]), "not_listed": max(0, len(rows) - LIST_LIMIT)}


def _grouped(entries: Sequence[ledger.Entry], key, fields) -> dict[str, object]:
    groups: dict[object, list[ledger.Entry]] = {}
    for entry in entries:
        groups.setdefault(key(entry), []).append(entry)
    ordered = sorted(groups.values(), key=lambda g: (-len(g), str(key(g[0]))))
    return {
        "count": len(entries),
        "groups": [
            {**fields(group[0]), "count": len(group),
             **_short([_row(e) for e in group])}
            for group in ordered
        ],
    }


def _row(entry: ledger.Entry) -> dict[str, object]:
    row: dict[str, object] = {"path": shown(entry["path"])}
    if entry["state"] == UNHANDLED:
        row["reason"] = shown(entry["reason"])
    return row


def queue_counts(decisions: Sequence[ladder.Decision]) -> dict[str, object]:
    waiting = Counter(d.person_kind for d in decisions if d.status == ladder.WAITING_PERSON)
    return {"count": sum(waiting.values()),
            "kinds": {kind: waiting[kind] for kind in ladder.PERSON_KINDS}}


def rule_counts(decisions: Sequence[ladder.Decision]) -> dict[str, object]:
    settled = Counter(d.rule for d in decisions if d.status == ladder.DECIDED and d.rule)
    return {"count": sum(settled.values()),
            "rules": {rule: settled[rule] for rule in ladder.STANDING_RULES}}


def reused_counts(decisions: Sequence[ladder.Decision]) -> dict[str, object]:
    reused = Counter(
        str(d.reused.get("match_kind"))
        for d in decisions
        if d.status == ladder.DECIDED and d.reused
    )
    return {
        "count": sum(reused.values()),
        "match_kinds": {kind: reused[kind] for kind in ("exact", "perceptual", "near")},
    }


def ladder_counts(job: Job) -> dict[str, object]:
    return {
        "decisions": len(job.decisions),
        "waiting_for_jev": sum(1 for d in job.decisions if d.status == ladder.OPEN),
        "waiting_for_claude": sum(
            1 for d in job.decisions
            if d.status == ladder.WAITING_CLAUDE and d.kind != ladder.PLACEMENT
        ),
        "waiting_for_card_writer": sum(1 for d in job.decisions if placement.needs_target(d)),
        "person_queue": queue_counts(job.decisions),
        "settled_by_rule": rule_counts(job.decisions),
        "reused": reused_counts(job.decisions),
    }


def _documents(job: Job) -> dict[str, object]:
    """The records made so far. Raises when an element of one has no state."""
    count, states, masked, cited, changes = Records(job.ledger_path.parent).totals()
    waiting = sum(1 for e in job.entries
                  if extractable(e) and e["state"] == CLAIMED and shown(e["path"]) not in cited)
    return {"records": count, "files_waiting": waiting,
            "elements": {state: states[state] for state in ledger.ELEMENT_STATES},
            "masked": dict(sorted(masked.items())),
            "tracked_changes": dict(changes)}


def _diagrams(job: Job) -> dict[str, object]:
    """Where the diagrams stand. Raises when a shape or a picture has no state."""
    resolved = current(job)
    records = resolved.records if resolved else []
    elements = resolved.ledger if resolved else []
    ledger.verify_elements(elements)
    states = Counter(str(e["state"]) for e in elements)
    return {"records": len(records),
            "elements": {state: states[state] for state in ledger.ELEMENT_STATES},
            "edges": edge_counts(records),
            **({"pictures": picture_counts(resolved)} if resolved else {})}


def _bloat(job: Job) -> dict[str, object]:
    """What the records leave out as bloat, by rule and by actor."""
    records = Records(job.ledger_path.parent)
    return bloat_counts(e for version in records.all() for e in records.elements(version))


def _sheets(job: Job) -> dict[str, object]:
    """The mapping records and table records made so far. Raises when an element of one has no
    state."""
    kinds = Counter(dict.fromkeys(SHEET_HANDLERS, 0))
    states = Counter(dict.fromkeys(ledger.ELEMENT_STATES, 0))
    masked: Counter = Counter()
    counts: Counter = Counter()
    checked: dict[str, list[int]] = {}
    cited: set[str] = set()
    for kind in SHEET_HANDLERS:
        records = Records(job.ledger_path.parent, KINDS[kind])
        made, of_kind, of_masks, files, _ = records.totals()
        kinds[kind] += made
        states.update(of_kind)
        masked.update(of_masks)
        cited.update(files)
        for version in records.all():
            header = records.header(version)
            for key, value in header["counts"].items():
                if isinstance(value, int) and not isinstance(value, bool):
                    counts[key] += value
            for what, (found, total) in header["checked"].items():
                held = checked.setdefault(what, [0, 0])
                held[0] += found
                held[1] += total
    waiting = sum(1 for e in job.entries
                  if sheet_extractable(e) and e["state"] == CLAIMED
                  and shown(e["path"]) not in cited)
    return {"records": dict(kinds), "files_waiting": waiting,
            "elements": {state: states[state] for state in ledger.ELEMENT_STATES},
            "masked": dict(sorted(masked.items())), "counts": dict(counts), "checked": checked}


def _near_duplicates(job: Job) -> dict[str, object]:
    """Bounded near-duplicate summary from the scan's SimHash + Jaccard check."""
    held = job.record.get("near_duplicates")
    if not isinstance(held, dict):
        return {
            "threshold": DEFAULT_THRESHOLD,
            "checked": 0,
            "count": 0,
            "pairs": [],
            "not_listed": 0,
        }
    raw_pairs = held.get("pairs")
    pairs = list(raw_pairs) if isinstance(raw_pairs, list) else []
    count = int(held.get("count", len(pairs)))
    return {
        "threshold": held.get("threshold", DEFAULT_THRESHOLD),
        "checked": int(held.get("checked", 0)),
        "count": count,
        "pairs": pairs[:LIST_LIMIT],
        "not_listed": max(0, count - min(len(pairs), LIST_LIMIT)),
    }


def _placements(job: Job) -> dict[str, object]:
    """Where the placements of elements stand."""
    found = placement.placements(job.decisions)
    return {
        "elements": len(found),
        **placement.counts(found),
        "changes_waiting": sum(1 for d in found if placement.waits_for_change(d)),
        "waiting_for_card_writer": sum(1 for d in found if placement.needs_target(d)),
        **placement.unplaced_summary(job, limit=LIST_LIMIT),
    }


def summarise(job: Job) -> dict[str, object]:
    entries = job.entries
    ledger.verify(entries, int(str(job.record["folder_files"])))
    ladder.verify(job.decisions)
    actors = Counter(str(e["decided_by"] or "nobody") for e in entries)
    states = Counter(e["state"] for e in entries)
    handlers = Counter(str(e["handler"] or f"({e['state']})") for e in entries)
    routing = job.record["routing_file"]
    families = Counter(str(e["family"]) for e in entries)
    mismatched = [e for e in entries if e["extension_mismatch"]]
    credentials = [e for e in entries if is_credential(e)]
    table_guards = table_guard_summary(job.ledger_path.parent, limit=LIST_LIMIT)
    return {
        "job": job.record["job"],
        "folder": shown(job.record["root"]),
        "files": len(entries),
        "states": {state: states[state] for state in STATES},
        "unhandled": _grouped(
            [e for e in entries if e["state"] == UNHANDLED],
            key=lambda e: e["format"], fields=lambda e: {"format": e["format"]}),
        "ambiguous": _grouped(
            [e for e in entries if e["state"] == AMBIGUOUS],
            key=lambda e: (e["format"], tuple(e["candidates"])),  # type: ignore[arg-type]
            fields=lambda e: {"format": e["format"], "candidates": e["candidates"]}),
        "credentials": _grouped(
            credentials, key=credential_kind,
            fields=lambda e: {"kind": credential_kind(e)}),
        "members": {
            "checked": sum(int(str(e.get("members_checked", 0))) for e in entries),
            "files_excluded_through_a_member": sum(1 for e in credentials if e.get("member")),
        },
        "handlers": dict(sorted(handlers.items())),
        "decided_by": {actor: actors[actor] for actor in (*ladder.ACTORS, "nobody")},
        "ladder": ladder_counts(job),
        "pinned": sum(1 for e in entries if e["pin"] and e["state"] == CLAIMED),
        "unused_pins": job.record["unused_pins"],
        "routing_file": routing and shown(routing),
        "extension_mismatches": {
            "count": len(mismatched),
            **_short([{"path": shown(e["path"]), "note": e["extension_mismatch"]}
                      for e in mismatched]),
        },
        "families": {
            "count": len(families),
            "with_several_files": sum(1 for n in families.values() if n > 1),
        },
        "near_duplicates": _near_duplicates(job),
        "documents": _documents(job),
        "diagrams": _diagrams(job),
        "bloat": _bloat(job),
        "sheets": _sheets(job),
        "bulk_tables": table_guards["bulk_tables"],
        "duplicate_tables": table_guards["duplicate_tables"],
        "duplicate_scan_skipped": table_guards["duplicate_scan_skipped"],
        "placements": _placements(job),
        "ledger": shown(job.ledger_path),
    }


def coverage(store: JobStore, job_id: str) -> dict[str, object]:
    """The summary of a stored job. Raises when an entry has no state or the counts differ."""
    return summarise(store.load(job_id))
