"""`extract_sheets`: from the spreadsheets that the mapping and table handlers claimed in a job to
their records. No converter and no model is involved: XLSX and CSV files are read natively.

Where code is unsure of a header row or of a row that may be a title, the run puts a question on
the escalation ladder, for `decide` to take up, or into the person queue when no model may see it.
A later run builds a record again when the answer to one of its questions changed.

What comes back to the caller is ids, counts and short lists, with the left-out elements and the
gaps first. It never holds a whole sheet.
"""
from __future__ import annotations

import io
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import msoffcrypto

from hive.ingest import extraction, fingerprints, ledger, masking
from hive.ingest import records as store_files
from hive.ingest.credentials import named_like_keys
from hive.ingest.detect import EXCEL_PASSWORD, protected_but_readable
from hive.ingest.excerpt import STATE_BYTES, bounded
from hive.ingest.extraction import Failed, Identity
from hive.ingest.jobs import JobStore
from hive.ingest.ladder import CODE, UNHANDLED_FILE, Decision, last_number
from hive.ingest.names import shown
from hive.ingest.records import KINDS, Records
from hive.ingest.selection import (
    SHEET_HANDLERS,
    claimant,
    sheet_extractable,
    waiting_for_a_sheet_decision,
    waiting_for_a_sheet_reader,
)
from hive.ingest.sheets import questions
from hive.ingest.sheets.guard import table_guard_summary
from hive.ingest.sheets.read import SheetError
from hive.ingest.sheets.record import MAPPING, Record, build
from hive.ingest.summary import LIST_LIMIT


def _opened(data: bytes, entry: ledger.Entry) -> bytes:
    """The package of a workbook that opens with Excel's default password, checked for a
    credential. Any other file as it is."""
    if not protected_but_readable(cast(list[str], entry["evidence"])):
        return data
    plain = io.BytesIO()
    try:
        office = msoffcrypto.OfficeFile(io.BytesIO(data))
        office.load_key(password=EXCEL_PASSWORD)
        office.decrypt(plain)
    except Exception as error:  # the library raises many types on hostile bytes
        raise Failed(f"the protected workbook cannot be opened: {type(error).__name__}") from error
    extraction.check_credentials(plain.getvalue(), Path(str(entry["path"])).name)
    return plain.getvalue()


def _verdicts(decisions: Sequence[Decision],
              files: Sequence[ledger.Entry]) -> dict[questions.Place, questions.Verdict]:
    """Where the decisions on the questions about these files stand."""
    paths = {str(e["path"]) for e in files}
    held: dict[questions.Place, questions.Verdict] = {}
    for decision in decisions:
        if decision.kind in questions.INSTRUCTIONS and paths.intersection(decision.subjects):
            asked = decision.steps[0]
            held[decision.kind, asked["sheet"], asked["row"]] = questions.Verdict(
                decision.id, decision.choice, decision.actor)
    return held


def _ask(store: JobStore, job_id: str, files: Sequence[ledger.Entry], record: Record) -> None:
    """Put each new question of a record on the ladder, where `decide` takes it up. A question
    that no model may see goes to the person queue, and names its sheet by number only."""
    number = last_number(store.load(job_id).decisions)
    first = files[0]
    for asked in record.questions:
        number += 1
        decision = Decision.new(
            f"d-{number:04d}", asked.kind, [str(e["path"]) for e in files],
            questions.options(asked.kind, record.kind == MAPPING))
        seen = asked.state
        sheet = asked.sheet + 1 if seen is None else repr(seen["sheet"])
        why = f"sheet {sheet}, row {asked.row}: {asked.why}"
        judged = {} if seen is None else {"state": bounded(
            {"path": shown(first["path"]), "format": first["format"], **seen}, STATE_BYTES)}
        if "state" in judged:
            decision.fingerprints = fingerprints.sheet_fingerprints(
                asked.kind, list(decision.options), judged["state"])
        decision.step(CODE, "escalated", sheet=asked.sheet, row=asked.row, why=why, **judged)
        if seen is None:
            decision.to_person(UNHANDLED_FILE, list(decision.options), why)
        store.save_decision(job_id, decision)
        asked.element["decision"] = decision.id
        record.decisions[decision.id] = None


def _extract(root: Path, files: Sequence[ledger.Entry], base: str, kind: str,
             verdicts: dict[questions.Place, questions.Verdict]) -> tuple[Record, int]:
    entry = files[0]
    data = extraction.read_file(root, entry)
    opened = _opened(data, entry)
    closed = any(named_like_keys(str(e["path"])) for e in files)
    try:
        record = build(opened, str(entry["format"]), base, kind, verdicts, closed)
    except SheetError as error:
        raise Failed(str(error)) from error
    except (KeyError, IndexError, TypeError, ValueError, AttributeError, RecursionError) as error:
        raise Failed(f"the record could not be built: {type(error).__name__}: {error}") from error
    return record, len(data)


def _write(records: Records, namespace: str, identity: Identity, files: Sequence[ledger.Entry],
           record: Record, size: int) -> Path:
    first = files[0]
    states = Counter(str(e["state"]) for e in record.elements)
    header = {
        "type": f"{identity.kind}-record", "id": identity.record_id(namespace),
        "version": identity.version, "cite": record.base,
        "source": {
            "files": [shown(e["path"]) for e in files], "sha256": first["sha256"], "size": size,
            "format": first["format"], "family": shown(first["family"]),
            "file_version": first["file_version"],
        },
        "extracted": datetime.now(UTC).isoformat(timespec="seconds"),
        "checked": record.checked,
        "elements": {state: states[state] for state in ledger.ELEMENT_STATES},
        "decisions": record.decisions,
        "counts": record.counts, "sheets": record.sheets, "notes": record.notes,
    }
    return records.write(namespace, identity.name, identity.version, {
        store_files.RECORD: store_files.header_text(header),
        store_files.ROWS: store_files.lines(record.rows),
        store_files.LEDGER: store_files.lines(record.elements),
    })


def _add(totals: dict[str, list[int]], checked: dict[str, list[int]]) -> None:
    for what, (found, total) in checked.items():
        held = totals.setdefault(what, [0, 0])
        held[0] += found
        held[1] += total


def _made(records: Records, identity: Identity, standing: dict[str, str | None]) -> bool:
    """Whether the record exists, built with the answers as they stand."""
    version = records.path(identity.name, identity.version)
    return ((version / store_files.RECORD).is_file()
            and all(standing.get(decision) == choice
                    for decision, choice in records.header(version)["decisions"].items()))


def _kind(entry: ledger.Entry) -> str | None:
    return claimant(entry) if sheet_extractable(entry) else None


def extract_sheets(store: JobStore, job_id: str, namespace: str | None = None,
                   paths: Sequence[str] | None = None) -> dict[str, object]:
    """Make mapping records and table records for the spreadsheets of a job that have none yet,
    or whose answers changed, and summarise them."""
    with extraction.RUNNING:
        job = store.load(job_id)
        directory = job.ledger_path.parent
        namespace = extraction.namespace(directory, namespace)
        root = Path(str(job.record["root"]))
        identities = extraction.identities(job.entries, _kind)
        picked = extraction.chosen(
            job, paths, sheet_extractable, waiting_for_a_sheet_reader,
            "the mapping and table handlers do not extract it")
        wanted = dict.fromkeys(identities[str(e["path"])] for e in picked)
        held = {kind: Records(directory, KINDS[kind]) for kind in SHEET_HANDLERS}
        standing = {d.id: d.choice for d in job.decisions}
        done = [i for i in wanted if _made(held[i.kind], i, standing)]

        rows: list[dict[str, object]] = []
        failed: list[dict[str, str]] = []
        secrets: list[dict[str, str]] = []
        states: Counter = Counter()
        first: dict[str, list[ledger.Entry]] = {ledger.LEFT_OUT: [], ledger.GAP: []}
        masked: Counter = Counter()
        counts: Counter = Counter()
        checked: dict[str, list[int]] = {}
        kinds = Counter(dict.fromkeys(SHEET_HANDLERS, 0))
        for identity in [i for i in wanted if i not in done]:
            with store.locked(job_id):
                copies = extraction.copies(store, job_id, identities, identity, sheet_extractable)
                verdicts = _verdicts(store.load(job_id).decisions, copies)
            if not copies:
                continue
            base = f"{identity.record_id(namespace)}@{identity.version}"
            try:
                record, size = _extract(root, copies, base, identity.kind, verdicts)
            except extraction.Credential as found:
                store.replace(job_id, {str(copies[0]["path"]): extraction.secret(
                    copies[0], found.kind, found.member)})
                secrets.append({"path": shown(copies[0]["path"]), "kind": found.kind,
                                **({"member": shown(found.member)} if found.member else {})})
                continue
            except Failed as failure:
                reason = masking.message(shown(failure))
                store.replace(job_id, {
                    str(e["path"]): ledger.failed_entry(e, claimant(e), reason) for e in copies})
                failed.extend({"path": shown(e["path"]), "reason": reason} for e in copies)
                continue
            records = held[identity.kind]
            with store.locked(job_id):
                copies = extraction.copies(store, job_id, identities, identity, sheet_extractable)
                if not copies:
                    continue
                _ask(store, job_id, copies, record)
                target = _write(records, namespace, identity, copies, record, size)
            store.replace(job_id, {str(e["path"]): extraction.succeeded(e) for e in copies})
            # Only what a reply holds is kept: the records of a large job do not fit in memory.
            of_record = Counter(str(e["state"]) for e in record.elements)
            states.update(of_record)
            for state, listed in first.items():
                wanting = LIST_LIMIT - len(listed)
                listed.extend([e for e in record.elements if e["state"] == state][:wanting])
            masked.update(str(e["detector"]) for e in record.elements
                          if e["kind"] == ledger.MASKED)
            for key, value in record.counts.items():
                if isinstance(value, int) and not isinstance(value, bool):
                    counts[key] += value
            _add(checked, record.checked)
            kinds[identity.kind] += 1
            rows.append({
                "record": record.base, "kind": identity.kind, "path": shown(copies[0]["path"]),
                **record.counts, "checked": record.checked,
                "left_out": of_record[ledger.LEFT_OUT], "gaps": of_record[ledger.GAP],
                "directory": target.relative_to(directory).as_posix()})

        def listing(state: str) -> dict[str, object]:
            return extraction.in_state(states[state], first[state], state)

        job = store.load(job_id)
        rows.sort(key=lambda r: (-int(str(r["gaps"])), str(r["record"])))
        unread = [{"path": shown(e["path"]), "reason": f"format {e['format']} is not extracted yet"}
                  for e in job.entries if waiting_for_a_sheet_reader(e)]
        undecided = [{"path": shown(e["path"])} for e in job.entries
                     if waiting_for_a_sheet_decision(e)]
        guards = table_guard_summary(directory, limit=LIST_LIMIT)
        return {
            "job": job_id,
            "left_out": listing(ledger.LEFT_OUT),
            "gaps": listing(ledger.GAP),
            "namespace": namespace, "extracted": len(rows),
            "already_extracted": len(done),
            "failed": extraction.short(failed, "files"),
            "credentials": extraction.short(secrets, "files"),
            "record_kinds": dict(kinds),
            "counts": dict(counts),
            "checked": checked,
            "elements": {state: states[state] for state in ledger.ELEMENT_STATES},
            "masked": dict(sorted(masked.items())),
            "records": extraction.short(rows, "listed"),
            "bulk_tables": guards["bulk_tables"],
            "duplicate_tables": guards["duplicate_tables"],
            "duplicate_scan_skipped": guards["duplicate_scan_skipped"],
            "not_extracted_yet": extraction.short(unread, "files"),
            "waiting_for_a_decision": extraction.short(undecided, "files"),
            "job_directory": shown(directory),
        }
