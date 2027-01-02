"""Release elapsed holds and hand approved card and course files to the configured corpus."""

import json
import logging
import os
import re
import shutil
import tempfile
from base64 import b64decode
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from time import monotonic
from typing import Literal, Protocol
from urllib.parse import quote

import httpx
from psycopg import Connection
from psycopg.rows import DictRow

from hive.core.corpus import UNREADABLE, split_card
from hive.learn.course import COURSES
from hive.serve.retrieval import Corpus

from . import changes, corpus_checks, courses, export, history
from .db import Identity, Store
from .review import Review, clock, current
from .review_checks import (
    SHARED,
    WHOLE,
    check_card,
    corpus_id,
    corpus_path,
    note_versions,
    statement_key,
)

LOG = logging.getLogger(__name__)
LOCK = history.LOCK
# "differs" is a repository whose card or course files no longer read as Hive's history says they do.
Result = Literal["published", "pending", "failed", "differs"]
FAILURES = {
    "failed": "The corpus checks rejected the change.",
    "differs": "A file in the corpus repository differs from Hive's history. Import the "
               "repository's history, then file it again.",
}


@dataclass(frozen=True)
class Plan:
    decision_id: str
    job: str
    # The files to write by corpus path, None for one to remove, and the card files by card id.
    changes: dict[str, str | None]
    versions: dict[str, str]
    # What a change or course expects at each path, None for a new file. None for a note,
    # whose replaced card the corpus may hold in another form.
    expected: dict[str, str | None] | None
    content: str
    new_id: str | None
    target_id: str | None
    ends: date
    # The history to check this publication against, or None when its job already passed.
    unchecked: dict[str, str | None] | None
    # The course draft this publishes, or None for cards.
    course: DictRow | None = None


class Publisher(Protocol):
    def publish(self, job: str, changes: dict[str, str | None],
                expected: dict[str, str | None] | None = None) -> Result: ...


class Export:
    """Publication that ends in Hive's own history, which the worker writes out to a folder."""

    def publish(self, job: str, changes: dict[str, str | None],
                expected: dict[str, str | None] | None = None) -> Result:
        return "published"


class Outbox:
    """A directory rename exposes the complete change, including retirement of a replaced card.
    The manifest names the files the change writes and, apart, any it removes."""

    def __init__(self, root: Path):
        if not root.is_absolute() or not root.is_dir():
            raise ValueError("HIVE_APP_PUBLICATION_OUTBOX must name an existing absolute directory.")
        self.root = root

    def publish(self, job: str, changes: dict[str, str | None],
                expected: dict[str, str | None] | None = None) -> Result:
        dest = self.root / job
        written = {path: text for path, text in changes.items() if text is not None}
        manifest = {"files": sorted(written)}
        if removed := sorted(changes.keys() - written.keys()):
            manifest["removed"] = removed
        if dest.is_dir():
            # A retry after a database rollback must be the same change.
            listed = dest / "manifest.json"
            same = listed.is_file() and listed.read_text(encoding="utf-8") == json.dumps(manifest)
            return "published" if same and all(
                (dest / path).is_file() and (dest / path).read_text(encoding="utf-8") == text
                for path, text in written.items()) else "failed"
        stage = Path(tempfile.mkdtemp(dir=self.root, prefix=".stage-"))
        try:
            for path, content in written.items():
                card = stage / path
                card.parent.mkdir(parents=True, exist_ok=True)
                card.write_text(content, encoding="utf-8")
            (stage / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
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

    def _file(self, path: str, ref: str) -> str | None:
        """The text of a file at `ref`, or None when there is none."""
        try:
            found = self._api("GET", f"/contents/{quote(path, safe='/')}", params={"ref": ref})
        except httpx.HTTPStatusError as error:
            if error.response.status_code != 404:
                raise
            return None
        return b64decode(found["content"]).decode("utf-8", "replace")

    def publish(self, job: str, changes: dict[str, str | None],
                expected: dict[str, str | None] | None = None) -> Result:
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
            for path, content in changes.items():
                if expected is not None:
                    # Never undo an edit made in the repository that Hive has not seen.
                    if self._file(path, head) != expected[path]:
                        return "differs"
                    continue
                # Do not overwrite an existing new-card path or retire a missing card.
                assert content is not None  # Only a change or course removes, and it names what it expects.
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
                # A null sha removes the file from the tree.
                {"path": path, "mode": "100644", "type": "blob",
                 **({"sha": None} if text is None else {"content": text})}
                for path, text in sorted(changes.items())]})["sha"]
            commit = self._api("POST", "/git/commits", json={"message": f"Hive review {job}",
                                                              "tree": new_tree, "parents": [head]})["sha"]
            self._api("POST", "/git/refs", json={"ref": f"refs/heads/{branch}", "sha": commit})
        self._api("POST", "/pulls", json={"head": branch, "base": base, "title": f"Hive review {job}"})
        return "pending"


def _day(value: object) -> date | None:
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


def _sync(conn: Connection[DictRow], card_id: str, content: str) -> None:
    """Carry a change to the queue row of a card first published as a note, which project
    reads and later replacements are made from."""
    try:
        header = split_card(content)[0]
    except UNREADABLE:
        header = {}
    title, summary, tags, status = (header.get(key) for key in ("title", "description", "tags", "status"))
    conn.execute(
        """UPDATE hive_app.cards SET body=%s, title=COALESCE(%s,title), summary=COALESCE(%s,summary),
                  topics=COALESCE(%s,topics), status=COALESCE(%s,status), since=%s, until=%s
            WHERE published_id=%s AND status IN ('approved','superseded','retired')""",
        (content, title if isinstance(title, str) else None, summary if isinstance(summary, str) else None,
         [str(tag) for tag in tags] if isinstance(tags, list) else None,
         status if status in ("approved", "superseded", "retired") else None,
         _day(header.get("since")), _day(header.get("until")), card_id))


def _touched(conn: Connection[DictRow], project: str, row: DictRow) -> set[str]:
    """The existing cards and courses that publishing a queue row rewrites."""
    if row["proposed_type"] == "course":
        return {f"{COURSES}/{draft['course_id']}" for draft in conn.execute(
            "SELECT course_id FROM hive_app.course_drafts WHERE project_slug=%s AND draft_id=%s",
            (row["project_slug"], row["id"])).fetchall()}
    if row["proposed_type"] == "change":
        return {edit["card_id"] for edit in conn.execute(
            "SELECT card_id FROM hive_app.change_edits WHERE project_slug=%s AND change_id=%s",
            (row["project_slug"], row["id"])).fetchall()}
    if not row["replaces"]:
        return set()
    target = current(conn, project, row["replaces"])
    return {row["replaces"], *({target["published_id"] or target["id"]} if target else ())}


class ReviewWorker:
    def __init__(self, store: Store, publisher: Publisher | None, *, corpus: Corpus | None = None,
                 export_dir: Path | None = None):
        self.store = store
        self.publisher = publisher
        self.corpus = corpus
        self.export_dir = export_dir
        self._exported: tuple[int | None, int | None] | None = None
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
        self.refresh_export()

    def refresh_export(self) -> None:
        """Keep the export folder at the newest version, whether a review or an import added it."""
        if self.export_dir is None:
            return
        with self.store.scope(Identity("", ())) as conn:
            self._enable(conn)
            found = conn.execute(
                """SELECT (SELECT max(version_id) FROM hive_app.card_versions) AS cards,
                          (SELECT max(version_id) FROM hive_app.course_versions) AS courses"""
            ).fetchall()[0]
            newest = (found["cards"], found["courses"])
        if newest == self._exported:
            return
        try:
            export.export(self.store, self.export_dir)
        except (OSError, ValueError) as error:
            LOG.error("Hive could not write the export folder; it will try again: %s", error)
            return
        self._exported = newest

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
        if plan.unchecked is not None and not self._checked(row, plan):
            return
        # Network and disk work run outside the lock and any transaction. Only a verdict from the
        # corpus rejects a card; an unreachable or misconfigured corpus leaves it waiting.
        try:
            result = (self.publisher.publish(plan.job, plan.changes) if plan.expected is None
                      else self.publisher.publish(plan.job, plan.changes, plan.expected))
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
            if result != "published":
                self._fail(conn, row, plan.decision_id, FAILURES[result])
                return
            self._record(conn, row, plan)
            if plan.course is not None:
                conn.execute("""UPDATE hive_app.cards SET status='applied',publication_pending=false,
                    publication_error=NULL WHERE project_slug=%s AND id=%s""", (project, card_id))
                return
            if plan.new_id is None:
                conn.execute("""UPDATE hive_app.cards SET status='applied',publication_pending=false,
                    publication_error=NULL WHERE project_slug=%s AND id=%s""", (project, card_id))
                for edited, content in plan.versions.items():
                    _sync(conn, edited, content)
                return
            conn.execute("""UPDATE hive_app.cards SET status='approved',publication_pending=false,body=%s,
                published_id=%s,publication_error=NULL WHERE project_slug=%s AND id=%s""",
                         (plan.content, plan.new_id, project, card_id))
            if plan.target_id:
                conn.execute("UPDATE hive_app.cards SET status='superseded',until=%s WHERE project_slug=%s AND id=%s",
                             (plan.ends, project, plan.target_id))

    @staticmethod
    def _record(conn: Connection[DictRow], row: DictRow, plan: Plan) -> None:
        trail = history.approvals(conn, row["project_slug"], row["id"])
        author = row["display_author"] or row["submitted_by"] or "Unknown"
        for card_id, content in plan.versions.items():
            history.record(conn, card_id, content, source="review", origin=plan.job, approvals=trail,
                           changed_by=author, summary=row["title"])
        if plan.course is not None:
            courses.record(conn, plan.course["course_id"], plan.course["files"], source="review",
                           origin=plan.job, approvals=trail, changed_by=author, summary=row["title"])

    def _back_off(self, job: str) -> None:
        delay = min(self._polls.get(job, (0.0, 30.0))[1] * 2, 600.0)
        self._polls[job] = (monotonic() + delay, delay)

    def _plan(self, conn: Connection[DictRow], row: DictRow, decision_id: str,
              effective_at: datetime) -> Plan | None:
        """Re-check an approved card and build its change; None when it was sent back or must wait."""
        change = row["proposed_type"] == "change"
        course = row["proposed_type"] == "course"
        key = (row["project_slug"], row["id"])
        if change:
            changes.load(conn, row)
        elif course:
            courses.load(conn, row)
        if (row["proposed_type"] in SHARED or row.get("shared")) and not conn.execute(
                """SELECT 1 FROM hive_app.approval_decisions
            WHERE project_slug=%s AND card_id=%s AND level=1 AND status='applied' AND action IN ('approve','approve_and_replace')
            AND defaults->>'type' IN ('concept','correction','change','course')
            AND confirmation IS NOT NULL""",
                key).fetchone():
            self._fail(conn, row, decision_id, "Shared cards require a person's level 1 approval.")
            return None
        if check_card(row):
            self._fail(conn, row, decision_id, "The card did not pass its rule checks.")
            return None
        target = current(conn, row["project_slug"], row["replaces"]) if row["replaces"] else None
        if row["replaces"] and row["proposed_type"] not in SHARED and not target:
            self._fail(conn, row, decision_id, "The replacement is no longer current.")
            return None
        # A card whose change entered publication earlier is never overtaken by a later one.
        # Shared cards cross projects, so the cards it rewrites are looked for in every one.
        earlier = conn.execute("""SELECT c.project_slug,c.id,c.body,c.replaces,c.proposed_type
            FROM hive_app.cards c
            JOIN hive_app.approval_decisions d ON d.project_slug=c.project_slug AND d.card_id=c.id
                AND d.level=c.review_level AND d.status='applied'
            WHERE c.publication_pending AND c.id<>%s AND (d.take_effect_at,c.id)<(%s,%s)""",
                               (row["id"], effective_at, row["id"])).fetchall()
        ends = row["since"] or effective_at.astimezone(UTC).date()
        expected: dict[str, str | None] | None = None
        written: dict[str, str | None] | None = None
        if course:
            written, expected = courses.publication(row["course"])
            versions: dict[str, str] = {}
            new_id = None
        elif change:
            versions = {edit["card_id"]: edit["content"] for edit in row["edits"]}
            expected = {corpus_path(edit["card_id"]): edit["base"] for edit in row["edits"]}
            new_id = None
        else:
            statement = statement_key(row)
            approved = conn.execute("""SELECT body FROM hive_app.cards
                WHERE project_slug=%s AND id<>%s AND id<>%s AND NOT publication_pending AND status='approved'
                  AND (since IS NULL OR since <= (now() AT TIME ZONE 'UTC')::date)
                  AND (until IS NULL OR until > (now() AT TIME ZONE 'UTC')::date)""",
                                    (row["project_slug"], row["id"], target["id"] if target else "")).fetchall()
            if any(statement_key(c) == statement for c in approved):
                self._fail(conn, row, decision_id, "Another card in this project already has exactly this statement.")
                return None
            if any(c["project_slug"] == row["project_slug"] and c["proposed_type"] not in WHOLE
                   and statement_key(c) == statement for c in earlier):
                return None
            new_id = corpus_id(row)
            versions = note_versions(row, target, effective_at.astimezone(UTC).date())
        rewritten = set(versions) | _touched(conn, row["project_slug"], row)
        # The same card or course may not be in two pending changes.
        if any(rewritten & _touched(conn, c["project_slug"], c) for c in earlier):
            return None
        job = f"{decision_id}-{row['id']}"
        if not re.fullmatch(r"[a-f0-9-]+", job):
            raise ValueError("Invalid publication id.")
        unchecked = None
        if row["publication_checked"] != job:
            if change and self._overtaken(conn, row, versions):
                self._fail(conn, row, decision_id,
                           "A card in this change was changed after it was filed. File the change again.")
                return None
            if course:
                newest = courses.latest(conn, row["course"]["course_id"])
                if (newest["version_id"] if newest else None) != row["course"]["base_id"]:
                    self._fail(conn, row, decision_id, courses.OVERTAKEN)
                    return None
            unchecked = corpus_checks.snapshot(conn, row["project_slug"])
        if written is None:
            written = {corpus_path(card_id): content for card_id, content in versions.items()}
        content = row["body"] if new_id is None else versions[new_id]
        return Plan(decision_id, job, written, versions, expected, content, new_id,
                    target["id"] if target else None, ends, unchecked,
                    row["course"] if course else None)

    @staticmethod
    def _overtaken(conn: Connection[DictRow], row: DictRow, versions: dict[str, str]) -> bool:
        latest = history.latest(conn, list(versions))
        return any((latest.get(edit["card_id"]) or {}).get("version_id") != edit["base_id"]
                   for edit in row["edits"])

    def _checked(self, row: DictRow, plan: Plan) -> bool:
        """Run the corpus checks, which are too slow for the queue lock, and record the verdict."""
        assert plan.unchecked is not None
        if plan.course is not None:
            refused = courses.problem(plan.course, courses.overlay(self.corpus, plan.unchecked))
        else:
            errors = corpus_checks.findings(plan.unchecked, plan.versions, self.corpus,
                                            row["project_slug"], self.export_dir is not None)["errors"]
            refused = None
            if errors:
                # The messages quote what card headers say, so the card keeps a fixed sentence;
                # get_review_card returns them as card content, and the log tells the operator.
                LOG.warning("The corpus checks blocked a publication: %s", "; ".join(errors))
                refused = ("The corpus checks found new problems. Open the card in your assistant "
                           "to read them.")
        with self.store.scope(Identity("", ())) as conn:
            self._enable(conn)
            if refused:
                self._fail(conn, row, plan.decision_id, refused)
                return False
            conn.execute("UPDATE hive_app.cards SET publication_checked=%s WHERE project_slug=%s AND id=%s",
                         (plan.job, row["project_slug"], row["id"]))
        return True

    @staticmethod
    def _fail(conn: Connection[DictRow], row: DictRow, decision_id: str, reason: str) -> None:
        conn.execute("UPDATE hive_app.approval_decisions SET status='failed' WHERE decision_id=%s AND card_id=%s",
                     (decision_id, row["id"]))
        conn.execute("""UPDATE hive_app.cards SET publication_pending=false,publication_error=%s,
            level_since=clock_timestamp(),first_pull_at=NULL WHERE project_slug=%s AND id=%s""",
                     (reason, row["project_slug"], row["id"]))
