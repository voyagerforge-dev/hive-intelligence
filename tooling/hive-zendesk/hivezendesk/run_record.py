"""Small, project-local summaries of issue card generation, without ticket data."""
from __future__ import annotations

import json
import logging
from collections import Counter
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from .model import RunReport

log = logging.getLogger("hivezendesk")


class TicketRunRecords:
    def __init__(self, report: RunReport, clients_dir: str | Path, mode: str,
                 limit: int | None, dry_run: bool):
        self.report = report
        self.base = Path(clients_dir).resolve() if str(clients_dir).strip() else None
        self.mode = mode
        self.limit = limit
        self.dry_run = dry_run
        self.records: dict[Path, dict] = {}
        self.current: Path | None = None
        self.clients_done = False
        self.baseline = Counter[str]()

    def _counts(self) -> Counter[str]:
        rep = self.report
        counts = Counter(fetched=rep.fetched, written=rep.written,
                         ticket_failed=rep.failed, pii_held=rep.pii_held)
        # An ordinary gate skip is not a failure. Keep only known failure classes,
        # never the support IDs, object keys, or raw exception texts.
        for _, reason in rep.skipped_reasons:
            code = reason.partition(":")[0]
            if code in {"distill-failed", "reshape-failed", "unparsable-key", "unreadable-card"}:
                counts[code.replace("-", "_")] += 1
        return counts

    def start_client(self, client: str, org_count: int) -> None:
        if self.dry_run:
            return
        self._finish_client()
        if self.base is None or not client or Path(client).name != client or client in {".", ".."}:
            log.warning("Skipping the support ticket run record: no valid project directory")
            return
        issues = self.base / client / "issues"
        self.current = issues
        self.baseline = self._counts()
        self.records[issues] = {
            "schema_version": 1, "job": "support_tickets",
            "started_at": datetime.now(UTC).isoformat(),
            "input": {"source": "r2_staged_cards_and_ticket_metadata" if self.mode == "rebuild"
                      else "zendesk_closed_tickets", "client": client, "mode": self.mode,
                      "org_count": org_count, "limit": self.limit},
        }

    def _finish_client(self) -> None:
        if self.current is None:
            return
        result = self._counts() - self.baseline
        record = self.records[self.current]
        record["finished_at"] = datetime.now(UTC).isoformat()
        record["input"]["item_count"] = result.pop("fetched", 0)
        record["cards_written"] = result.pop("written", 0)
        record["failures"] = dict(result)
        record["outcome"] = "partial" if result else "ok"
        self.current = None

    def finish_clients(self) -> None:
        self._finish_client()
        self.clients_done = True

    def save(self, failed: bool = False) -> None:
        in_flight = self.current
        self._finish_client()
        if failed:
            if self.clients_done:
                blamed = list(self.records.values())
            else:
                blamed = [self.records[in_flight]] if in_flight is not None else []
            for record in blamed:
                record["outcome"] = "failed"
                record["failures"]["run_failed"] = 1
        for issues, record in self.records.items():
            try:
                issues.mkdir(parents=True, exist_ok=True)
                with TemporaryDirectory(dir=issues) as temp:
                    pending = Path(temp) / ".hive-tickets.run.json"
                    pending.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
                    pending.replace(issues / pending.name)
            except OSError:
                log.exception("Could not write support ticket run record")


@contextmanager
def record_run(report: RunReport, clients_dir: str | Path, mode: str, limit: int | None,
               dry_run: bool):
    records = TicketRunRecords(report, clients_dir, mode, limit, dry_run)
    try:
        yield records
    except Exception:
        records.save(failed=True)
        raise
    else:
        records.save()
