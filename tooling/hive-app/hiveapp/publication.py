"""Release elapsed holds and hand approved card files to the configured corpus."""

import json
import logging
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath
from time import monotonic
from typing import Literal, Protocol
from urllib.parse import quote

import httpx
from psycopg import Connection
from psycopg.rows import DictRow

from .cards import CARD_ID, _header
from .db import Identity, Store
from .review import Review, clock, current
from .review_checks import SHARED, check_card, render_card, shared_product, statement_key

LOG = logging.getLogger(__name__)
LOCK = 626154229
Result = Literal["published", "pending", "failed"]
CLIENT_FOLDERS = {"memory": "memory", "issue": "issues"}


@dataclass(frozen=True)
class Plan:
    decision_id: str
    job: str
    changes: dict[str, str]
    content: str
    new_id: str
    target_id: str | None
    ends: date


class Publisher(Protocol):
    def publish(self, job: str, changes: dict[str, str]) -> Result: ...


class Outbox:
    """A directory rename exposes the complete change, including retirement of a replaced card."""

    def __init__(self, root: Path):
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("HIVE_APP_PUBLICATION_OUTBOX must name an existing absolute directory.")
        self.root = root

    def publish(self, job: str, changes: dict[str, str]) -> Result:
        dest = self.root / job
        if dest.is_dir():
            # A retry after a database rollback must be the same change.
            return "published" if all((dest / path).is_file() and (dest / path).read_text() == text
                                      for path, text in changes.items()) else "failed"
        stage = Path(tempfile.mkdtemp(dir=self.root, prefix=".stage-"))
        try:
            for path, content in changes.items():
                card = stage / path
                card.parent.mkdir(parents=True, exist_ok=True)
                card.write_text(content, encoding="utf-8")
            (stage / "manifest.json").write_text(json.dumps({"files": sorted(changes)}), encoding="utf-8")
            os.rename(stage, dest)
        finally:
            if stage.exists():
                shutil.rmtree(stage)
        return "published"


class GitHub:
    """Open one atomic corpus change. The corpus's required checks and auto-merge own merging."""

    def __init__(self, repository: str, token: str, *, client: httpx.Client | None = None):
        self.repository = repository
        self.client = client or httpx.Client(base_url="https://api.github.com", timeout=4,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})

    def _api(self, method: str, path: str, **kwargs):
        response = self.client.request(method, f"/repos/{self.repository}{path}", **kwargs)
        response.raise_for_status()
        return response.json()

    def publish(self, job: str, changes: dict[str, str]) -> Result:
        branch = f"hive-review/{job}"
        owner = self.repository.split("/")[0]
        pulls = self._api("GET", "/pulls", params={"head": f"{owner}:{branch}", "state": "all"})
        if pulls:
            pull = self._api("GET", f"/pulls/{int(pulls[0]['number'])}")
            if pull["merged"]:
                return "published"
            if pull["state"] == "closed":
                return "failed"
            # The corpus closes a rejected change; a running or not-yet-present check
            # is not evidence of rejection. Never treat missing checks as success.
            return "pending"
        base = self._api("GET", "")["default_branch"]
        ref = f"/git/ref/heads/{quote(branch, safe='/')}"
        try:
            self._api("GET", ref)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            head = self._api("GET", f"/git/ref/heads/{quote(base, safe='/')}")["object"]["sha"]
            tree = self._api("GET", f"/git/commits/{head}")["tree"]["sha"]
            # Do not overwrite an existing new-card path or retire a missing card.
            for path, content in changes.items():
                exists = True
                try:
                    self._api("GET", f"/contents/{quote(path, safe='/')}", params={"ref": head})
                except httpx.HTTPStatusError as error:
                    if error.response.status_code != 404:
                        raise
                    exists = False
                if exists != ("status: superseded\n" in content.split("---", 2)[1]):
                    return "failed"
            new_tree = self._api("POST", "/git/trees", json={"base_tree": tree, "tree": [
                {"path": path, "mode": "100644", "type": "blob", "content": text}
                for path, text in sorted(changes.items())]})["sha"]
            commit = self._api("POST", "/git/commits", json={"message": f"Hive review {job}",
                                                              "tree": new_tree, "parents": [head]})["sha"]
            self._api("POST", "/git/refs", json={"ref": f"refs/heads/{branch}", "sha": commit})
        self._api("POST", "/pulls", json={"head": branch, "base": base, "title": f"Hive review {job}"})
        return "pending"


def corpus_id(row: DictRow) -> str:
    if row["published_id"]:
        return row["published_id"]
    note = f"note-{row['id']}"
    if row["proposed_type"] not in SHARED:
        folder = CLIENT_FOLDERS.get(row["proposed_type"])
        if folder is None:
            raise ValueError(f"Unsupported client card type: {row['proposed_type']!r}.")
        return f"clients/{row['project_slug']}/{folder}/{note}"
    product = shared_product(_header(row["body"])[0])
    if product is None:
        raise ValueError("A shared card needs a product.")
    slug = re.sub(r"[^a-z0-9]+", "-", row["title"].lower()).strip("-")[:60].rstrip("-")
    # The note id keeps every published card on its own path.
    name = f"{slug}-{row['id']}" if slug else note
    return f"{product}/corrections/{name}" if row["proposed_type"] == "correction" else f"{product}/{name}"


def corpus_path(card_id: str) -> str:
    if not CARD_ID.fullmatch(card_id) or {".", ".."}.intersection(card_id.split("/")):
        raise ValueError("Invalid corpus card id.")
    path = PurePosixPath(f"{card_id}.md")
    return str(path if card_id.startswith("clients/") else "concepts" / path)


class ReviewWorker:
    def __init__(self, store: Store, publisher: Publisher | None):
        self.store = store
        self.publisher = publisher
        self._polls: dict[str, tuple[float, float]] = {}

    @staticmethod
    def _enable(conn: Connection[DictRow]) -> None:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
        conn.execute("SELECT set_config('hive_app.review_worker','yes',true), set_config('hive_app.review_write','yes',true)")

    def tick(self) -> None:
        with self.store.scope(Identity("", ())) as conn:
            self._enable(conn)
            now = clock(conn)
            elapsed = conn.execute("""SELECT * FROM hive_app.approval_decisions
                    WHERE status='held' AND take_effect_at <= %s ORDER BY decided_at, decision_id""", (now,)).fetchall()
            for decision in elapsed:
                key = (decision["project_slug"], decision["card_id"])
                row = conn.execute("SELECT * FROM hive_app.cards WHERE project_slug=%s AND id=%s", key).fetchall()[0]
                self._release(conn, row, decision)
            pending = conn.execute("""SELECT project_slug,id FROM hive_app.cards WHERE publication_pending
                                      ORDER BY id""").fetchall()
        for row in pending:
            self._publish(row["project_slug"], row["id"])

    @staticmethod
    def _release(conn: Connection[DictRow], row: DictRow, decision: DictRow) -> None:
        key = (row["project_slug"], row["id"])
        change = decision["action"] == "change"
        conn.execute("UPDATE hive_app.approval_decisions SET status=%s WHERE decision_id=%s AND card_id=%s",
                     ("changed" if change else "applied", decision["decision_id"], row["id"]))
        if change:
            Review.apply_defaults(conn, row, decision["defaults"], decision["take_effect_at"], change_only=True)
            return
        if decision["action"] == "decline":
            conn.execute("UPDATE hive_app.cards SET status='declined',decline_reason=%s WHERE project_slug=%s AND id=%s",
                         (decision["reason"], *key))
            return
        options = decision["defaults"]
        effect = decision["take_effect_at"]
        Review.apply_defaults(conn, row, options, effect)
        key = (options["project"], row["id"])
        if row["review_level"] < len(options["route"]):
            conn.execute("""UPDATE hive_app.cards SET review_level=review_level+1,level_since=%s,first_pull_at=NULL
                             WHERE project_slug=%s AND id=%s""", (effect, *key))
        else:
            conn.execute("UPDATE hive_app.cards SET publication_pending=true WHERE project_slug=%s AND id=%s", key)

    def _publish(self, project: str, card_id: str) -> None:
        if self.publisher is None:
            return
        with self.store.scope(Identity("", ())) as conn:
            self._enable(conn)
            row = conn.execute("SELECT * FROM hive_app.cards WHERE project_slug=%s AND id=%s AND publication_pending",
                               (project, card_id)).fetchone()
            if row is None:
                return
            decision = conn.execute("""SELECT decision_id,take_effect_at FROM hive_app.approval_decisions
                    WHERE project_slug=%s AND card_id=%s AND status='applied' AND level=%s""",
                                    (project, card_id, row["review_level"])).fetchall()[0]
            try:
                plan = self._plan(conn, row, decision["decision_id"], decision["take_effect_at"])
            except ValueError:
                self._fail(conn, row, decision["decision_id"], "The corpus could not accept the card.")
                return
        if plan is None or self._polls.get(plan.job, (0.0, 0.0))[0] > monotonic():
            return
        # Network and disk work run outside the lock and any transaction. Only a verdict from the
        # corpus rejects a card; an unreachable or misconfigured corpus leaves it waiting.
        try:
            result = self.publisher.publish(plan.job, plan.changes)
        except (httpx.HTTPError, OSError) as error:
            status = error.response.status_code if isinstance(error, httpx.HTTPStatusError) else None
            LOG.warning("Corpus unavailable; will retry publication (%s %s).", type(error).__name__, status or "")
            self._back_off(plan.job)
            return
        if result == "pending":
            self._back_off(plan.job)
            return
        self._polls.pop(plan.job, None)
        with self.store.scope(Identity("", ())) as conn:
            self._enable(conn)
            if conn.execute("SELECT 1 FROM hive_app.cards WHERE project_slug=%s AND id=%s AND publication_pending",
                            (project, card_id)).fetchone() is None:
                return
            if result == "failed":
                self._fail(conn, row, plan.decision_id, "The corpus checks rejected the change.")
                return
            conn.execute("""UPDATE hive_app.cards SET status='approved',publication_pending=false,body=%s,
                published_id=%s,publication_error=NULL WHERE project_slug=%s AND id=%s""",
                         (plan.content, plan.new_id, project, card_id))
            if plan.target_id:
                conn.execute("UPDATE hive_app.cards SET status='superseded',until=%s WHERE project_slug=%s AND id=%s",
                             (plan.ends, project, plan.target_id))

    def _back_off(self, job: str) -> None:
        delay = min(self._polls.get(job, (0.0, 30.0))[1] * 2, 600.0)
        self._polls[job] = (monotonic() + delay, delay)

    def _plan(self, conn: Connection[DictRow], row: DictRow, decision_id: str,
              effective_at: datetime) -> Plan | None:
        """Re-check an approved card and build its change; None when it was sent back or must wait."""
        key = (row["project_slug"], row["id"])
        if row["proposed_type"] in SHARED and not conn.execute("""SELECT 1 FROM hive_app.approval_decisions
            WHERE project_slug=%s AND card_id=%s AND level=1 AND status='applied' AND action IN ('approve','approve_and_replace')
            AND defaults->>'type' IN ('concept','correction') AND confirmation IS NOT NULL""", key).fetchone():
            self._fail(conn, row, decision_id, "Shared cards require a person's level 1 approval.")
            return None
        if check_card(row):
            self._fail(conn, row, decision_id, "The card did not pass its rule checks.")
            return None
        target = current(conn, row["project_slug"], row["replaces"]) if row["replaces"] else None
        if row["replaces"] and row["proposed_type"] not in SHARED and not target:
            self._fail(conn, row, decision_id, "The replacement is no longer current.")
            return None
        statement = statement_key(row)
        approved = conn.execute("""SELECT body FROM hive_app.cards
            WHERE project_slug=%s AND id<>%s AND id<>%s AND NOT publication_pending AND status='approved'
              AND (since IS NULL OR since <= (now() AT TIME ZONE 'UTC')::date)
              AND (until IS NULL OR until > (now() AT TIME ZONE 'UTC')::date)""",
                                (row["project_slug"], row["id"], target["id"] if target else "")).fetchall()
        if any(statement_key(c) == statement for c in approved):
            self._fail(conn, row, decision_id, "Another card in this project already has exactly this statement.")
            return None
        # A card whose change entered publication earlier is never overtaken by a later one.
        earlier = conn.execute("""SELECT c.id,c.body,c.replaces FROM hive_app.cards c
            JOIN hive_app.approval_decisions d ON d.project_slug=c.project_slug AND d.card_id=c.id
                AND d.level=c.review_level AND d.status='applied'
            WHERE c.publication_pending AND c.project_slug=%s AND c.id<>%s AND (d.take_effect_at,c.id)<(%s,%s)""",
                               (row["project_slug"], row["id"], effective_at, row["id"])).fetchall()
        if any(statement_key(c) == statement for c in earlier):
            return None
        linked_id = (target["published_id"] or target["id"]) if target else None
        new_id = corpus_id(row)
        content = render_card(row, status="approved", replaces=linked_id)
        changes = {corpus_path(new_id): content}
        ends = row["since"] or effective_at.astimezone(UTC).date()
        if target and linked_id:
            # The same card may not be in two pending replacement changes.
            if any(c["replaces"] in (target["id"], linked_id) for c in earlier):
                return None
            if corpus_path(linked_id) in changes:
                raise ValueError("The card would overwrite the card it replaces.")
            changes[corpus_path(linked_id)] = render_card(dict(target, until=ends), status="superseded")
        job = f"{decision_id}-{row['id']}"
        if not re.fullmatch(r"[a-f0-9-]+", job):
            raise ValueError("Invalid publication id.")
        return Plan(decision_id, job, changes, content, new_id, target["id"] if target else None, ends)

    @staticmethod
    def _fail(conn: Connection[DictRow], row: DictRow, decision_id: str, reason: str) -> None:
        conn.execute("UPDATE hive_app.approval_decisions SET status='failed' WHERE decision_id=%s AND card_id=%s",
                     (decision_id, row["id"]))
        conn.execute("""UPDATE hive_app.cards SET publication_pending=false,publication_error=%s,
            level_since=clock_timestamp(),first_pull_at=NULL WHERE project_slug=%s AND id=%s""",
                     (reason, row["project_slug"], row["id"]))
