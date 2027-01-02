"""Project-scoped review queue, exact-card tokens, and transactional decisions."""

import json
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta
from hashlib import sha256
from hmac import compare_digest, digest
from typing import Annotated, Literal
from uuid import uuid4

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, StringConstraints

from hive.serve.retrieval import Corpus

from . import changes, corpus_checks, courses
from .db import Identity, Store
from .review_checks import (
    BLIND,
    FINDINGS,
    GROUPS,
    READY,
    SHARED,
    WHOLE,
    check_card,
    note_versions,
    private_marker,
    render_card,
    review_group,
    statement_key,
)

HOLD = timedelta(minutes=2)
TOKEN_AGE = 86_400
UNAVAILABLE = "Card not available to this reviewer."
Id = Annotated[str, StringConstraints(strict=True, pattern=r"^[a-f0-9]{32}$")]
Version = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9]{1,12}\.[a-f0-9]{64}$")]
Project = Annotated[str, StringConstraints(strict=True, max_length=64, pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]
Target = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=512, pattern=r"^[\w./-]+$")]
Action = Literal["approve", "decline", "approve_and_replace", "change"]
Reason = Literal["already_known", "not_correct", "too_vague", "not_for_the_hive"]
# The words people read for each decline reason, on the pages and in chat forms.
DECLINE_LABELS: dict[str, str] = {"already_known": "Already known", "not_correct": "Not correct",
                                  "too_vague": "Too vague", "not_for_the_hive": "Not for the Hive"}
Type = Literal["memory", "issue", "concept", "correction"]
Path = Literal["elicitation", "enforced rules"]
Wrong = list[Literal["private_data"]]


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    card_id: Id
    version: Version
    action: Action
    reason: Reason | None = None
    project: Project | None = None
    type: Type | None = None
    product: Project | None = None
    # Empty string explicitly clears the replacement on a change.
    replaces: Target | Literal[""] | None = None
    wrong_findings: Wrong | None = None


def age(now: datetime, then: datetime | None) -> int | None:
    return max(0, int((now - then).total_seconds())) if then else None


def clock(conn: Connection[DictRow]) -> datetime:
    return conn.execute("SELECT clock_timestamp() AS now").fetchall()[0]["now"]


def current(conn: Connection[DictRow], project: str, card_id: str) -> DictRow | None:
    return conn.execute(
        """SELECT * FROM hive_app.cards WHERE project_slug = %s AND (id = %s OR published_id = %s)
            AND status = 'approved' AND (since IS NULL OR since <= (now() AT TIME ZONE 'UTC')::date)
            AND (until IS NULL OR until > (now() AT TIME ZONE 'UTC')::date)""",
        (project, card_id, card_id),
    ).fetchone()


class Review:
    def __init__(self, store: Store, secret: str, notes_link: str, corpus: Corpus | None = None,
                 complete_history: bool = False):
        self.store = store
        self.corpus = corpus
        self.complete_history = complete_history
        self.key = sha256(b"hive-review-version\x00" + secret.encode()).digest()
        self.notes_link = notes_link

    @contextmanager
    def _scope(self, user: Identity):
        with self.store.scope(user) as conn:
            # Serialize queue transitions, including exact-copy checks and project moves. Do not
            # hold this lock while waiting for a person to answer an elicitation.
            conn.execute("SELECT pg_advisory_xact_lock(626154229)")
            conn.execute("SELECT set_config('hive_app.review_write', 'yes', true)")
            yield conn

    def _roles(self, conn: Connection[DictRow], user: Identity) -> set[str]:
        roles = {r["name"] for r in conn.execute(
            "SELECT name FROM hive_app.approver_roles WHERE sign_in_group = ANY(%s)", (list(user.groups),),
        )}
        if self.store.admin_group in user.groups:
            roles.add("Administrator")
        return roles

    @staticmethod
    def _role(row: DictRow) -> str:
        return row["approval_route"][row["review_level"] - 1]["name"]

    @staticmethod
    def waiting_queue(conn: Connection[DictRow], project: str | None = None) -> list[DictRow]:
        return conn.execute("""
            SELECT c.*, hive_app.reviewer(c.approval_route) AS is_reviewer,
                   COALESCE(c.level_since, c.created_at) AS entered_at,
                   asked.asked_at, asked.asked, previous.display_name AS previous_approver,
                   ARRAY(SELECT d.subject FROM hive_app.approval_decisions d
                          WHERE d.project_slug=c.project_slug AND d.card_id=c.id
                            AND (d.status='applied' OR (d.status IN ('failed','rerouted') AND d.level<>c.review_level)))
                     AS previous_subjects
              FROM hive_app.cards c
              LEFT JOIN LATERAL (SELECT asked_at, asked FROM hive_app.review_clarifications a
                  WHERE a.project_slug=c.project_slug AND a.card_id=c.id AND a.level=c.review_level
                    AND a.asked_at >= COALESCE(c.level_since,c.created_at)
                  ORDER BY asked_at DESC LIMIT 1) asked ON true
              LEFT JOIN hive_app.approval_decisions previous ON previous.project_slug=c.project_slug
                AND previous.card_id=c.id AND previous.level=c.review_level-1 AND previous.status='applied'
             WHERE c.status='draft' AND c.proposed_type IS NOT NULL AND NOT c.publication_pending
               AND (%s::text IS NULL OR c.project_slug=%s)
               AND NOT EXISTS (SELECT 1 FROM hive_app.approval_decisions d
                   WHERE d.project_slug=c.project_slug AND d.card_id=c.id AND d.status='held')
             ORDER BY entered_at, c.project_slug, c.id
        """, (project, project)).fetchall()

    @staticmethod
    def _prepare(conn: Connection[DictRow], queue: list[DictRow]) -> None:
        if not queue:
            return
        scopes = sorted({r["project_slug"] for r in queue})
        active = conn.execute("""SELECT project_slug,id,published_id,review_revision,body FROM hive_app.cards
            WHERE project_slug=ANY(%s) AND status='approved'
              AND (since IS NULL OR since <= (now() AT TIME ZONE 'UTC')::date)
              AND (until IS NULL OR until > (now() AT TIME ZONE 'UTC')::date)""", (scopes,))
        copies = set()
        revisions = {}
        for card in active:
            project = card["project_slug"]
            copies.add((project, statement_key(card)))
            for name in (card["id"], card["published_id"]):
                if name:
                    revisions[project, name] = card["review_revision"]
        for row in queue:
            if row["proposed_type"] == "change":
                changes.load(conn, row)
            elif row["proposed_type"] == "course":
                courses.load(conn, row)
            row["target_revision"] = revisions.get((row["project_slug"], row["replaces"]))
            row["statement_key"] = statement_key(row)
            row["rule_findings"] = check_card(row, exact_copy=(row["project_slug"], row["statement_key"]) in copies)
            row["group"] = review_group(row, row["rule_findings"])

    def _signature(self, row: DictRow, user: Identity, timestamp: int) -> str:
        data = [timestamp, user.subject, row["project_slug"], row["id"], row["review_revision"],
                row["target_revision"], row["rule_findings"]]
        return digest(self.key, json.dumps(data, separators=(",", ":")).encode(), "sha256").hex()

    def _token(self, row: DictRow, user: Identity, now: datetime) -> str:
        timestamp = int(now.timestamp())
        return f"{timestamp}.{self._signature(row, user, timestamp)}"

    def _verify(self, row: DictRow, user: Identity, version: str, now: datetime) -> None:
        seconds, sep, signature = version.partition(".")
        if not sep or not seconds.isascii() or not seconds.isdecimal() or len(seconds) > 12:
            raise ValueError("Open the card or refresh the task list for a valid version token.")
        timestamp = int(seconds)
        if (not 0 <= int(now.timestamp()) - timestamp < TOKEN_AGE
                or not compare_digest(signature.encode(), self._signature(row, user, timestamp).encode())):
            raise ValueError("Open the card or refresh the task list for a valid version token.")

    @staticmethod
    def eligible(row: DictRow, roles: set[str], user: Identity) -> bool:
        return (user.subject not in row["previous_subjects"] and Review._role(row) in roles
                and not (row["blind_kind"] == "audit" and
                         (row["review_level"] != 1 or row["submitted_by"] == user.subject)))

    @staticmethod
    def _pull(conn: Connection[DictRow], user: Identity, now: datetime, rows: list[DictRow]) -> None:
        conn.execute("""UPDATE hive_app.seen_people SET last_pull_at=%s, last_pull_platform=%s
                       WHERE subject=%s AND (last_pull_at IS NULL OR last_pull_at <= %s)""",
                     (now, user.platform or "connector", user.subject, now))
        with conn.cursor() as cursor:
            cursor.executemany("""UPDATE hive_app.cards SET first_pull_at=%s
                           WHERE project_slug=%s AND id=%s AND first_pull_at IS NULL""",
                               [(now, r["project_slug"], r["id"]) for r in rows if r["first_pull_at"] is None])

    @staticmethod
    def _decision_counts(conn: Connection[DictRow], user: Identity, now: datetime,
                         since: datetime) -> dict:
        return conn.execute("""SELECT count(*) AS count, max(decided_at) AS latest,
                 count(*) FILTER (WHERE status='held' AND take_effect_at>%s) AS undo_open
              FROM hive_app.approval_decisions WHERE subject=%s AND decided_at > %s""",
                            (now, user.subject, since)).fetchall()[0]

    def digest_summary(self, conn: Connection[DictRow], user: Identity, now: datetime,
                       previous: datetime | None) -> tuple[dict, datetime] | None:
        """Read the same eligible queue without recording a pull or exposing card fields."""
        roles = self._roles(conn, user)
        if not roles:
            return None
        queue = self.waiting_queue(conn)
        waiting = [row for row in queue if self.eligible(row, roles, user)]
        if not waiting:
            return None
        self._prepare(conn, waiting)
        summary = self.summarize(conn, user, now, roles, queue, waiting)
        counts = Counter(row["project_slug"] for row in waiting)
        summary["by_project"] = [(p["name"], counts[p["slug"]]) for p in conn.execute(
            "SELECT slug, name FROM hive_app.projects WHERE slug = ANY(%s) ORDER BY lower(name), slug",
            (list(counts),),
        )]
        summary["decided_since_last_digest"] = (
            self._decision_counts(conn, user, now, previous)["count"]
            if previous else summary["decided_under_your_name_24h"]["count"]
        )
        return summary, waiting[0]["entered_at"]

    def summarize(self, conn: Connection[DictRow], user: Identity, now: datetime, roles: set[str],
                  queue: list[DictRow], waiting: list[DictRow]) -> dict:
        """Counts only. Shared by the connector and email digest."""
        decisions = self._decision_counts(conn, user, now, now - timedelta(hours=24))
        routes = conn.execute("SELECT roles FROM hive_app.approval_routes").fetchall() if roles else []
        levels = {i for route in routes for i, role in enumerate(route["roles"], 1) if role in roles}
        levels |= {i for row in queue for i, role in enumerate(row["approval_route"], 1) if role["name"] in roles}
        if "Administrator" in roles:
            levels.add(1)
        groups = Counter(r["group"] for r in waiting)
        return {
            **self.waiting_summary(now, waiting, levels),
            "by_group": {group: groups[group] for group in GROUPS},
            "other_levels": sum(self._role(r) not in roles for r in queue) if roles else 0,
            "decided_under_your_name_24h": dict(decisions) if roles else {"count": 0, "latest": None, "undo_open": 0},
            "next": "Say: show my Hive tasks." if roles else "You hold no approver role in Hive.",
            "notes_link": self.notes_link,
        }

    @staticmethod
    def waiting_summary(now: datetime, rows: list[DictRow], levels: set[int]) -> dict:
        """Summarize the oldest-first queue after the caller applies its visibility rules."""
        oldest = rows[0] if rows else None
        asked = [row["asked_at"] for row in rows if row["asked_at"] is not None]
        return {
            "waiting": len(rows), "oldest_age": age(now, oldest["entered_at"]) if oldest else None,
            "oldest_level": oldest["review_level"] if oldest else None,
            "by_level": [Review._level_summary(now, level, rows) for level in sorted(levels)],
            "waiting_for_clarification": {"count": len(asked), "oldest_age": age(now, min(asked, default=None))},
        }

    @staticmethod
    def _level_summary(now: datetime, level: int, rows: list[DictRow]) -> dict:
        dates = [r["entered_at"] for r in rows if r["review_level"] == level]
        return {"level": level, "waiting": len(dates), "oldest_age": age(now, min(dates, default=None))}

    @staticmethod
    def _send(conn: Connection[DictRow], user: Identity, row: DictRow, now: datetime,
              kind: str, output: bool = False) -> None:
        conn.execute("INSERT INTO hive_app.review_sends VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
                     (row["project_slug"], row["id"], user.subject, row["review_level"],
                      row["review_revision"], now, kind, output))

    @staticmethod
    def _key(row: DictRow) -> tuple:
        return row["project_slug"], row["review_level"], row["statement_key"]

    def tasks(self, user: Identity, *, counts_only: bool = False, project: str | None = None,
              level: int | None = None, limit: int = 25) -> dict:
        with self._scope(user) as conn:
            now = clock(conn)
            roles = self._roles(conn, user)
            allowed = project is None or conn.execute(
                "SELECT 1 FROM hive_app.projects WHERE slug=%s", (project,),
            ).fetchone() is not None
            queue = self.waiting_queue(conn, project) if roles and allowed else []
            if level is not None:
                queue = [r for r in queue if r["review_level"] == level]
            waiting = [r for r in queue if self.eligible(r, roles, user)]
            self._pull(conn, user, now, waiting)
            if not counts_only and not roles:
                return {"error": "You hold no approver role in Hive."}
            if not allowed:
                return {"error": "Project not available to this account."}
            self._prepare(conn, waiting)
            summary = self.summarize(conn, user, now, roles, queue, waiting)
            if counts_only:
                return summary
            copies = Counter(self._key(r) for r in waiting if not r["blind_kind"])
            groups: dict[str, list[dict]] = {g: [] for g in GROUPS}
            for row in sorted(waiting, key=lambda r: GROUPS.index(r["group"]))[:limit]:
                self._send(conn, user, row, now, "list")
                groups[row["group"]].append({
                    "card_id": row["id"], "version": self._token(row, user, now), "project": row["project_slug"],
                    "level": row["review_level"], "kind": "audit" if row["blind_kind"] == "audit" else
                    row["proposed_type"] if row["proposed_type"] in WHOLE else "replacement" if row["replaces"] and not row["blind_kind"] else "new card",
                    "card_content_title": row["title"], "card_content_submitter": row["display_author"],
                    "age": age(now, row["entered_at"]),
                    "group_size": 1 if row["blind_kind"] else copies[self._key(row)],
                    "marks": self._marks(row), "previous_approver": None if row["blind_kind"] == "audit"
                    else row["previous_approver"],
                })
            typical = conn.execute("""SELECT percentile_cont(.5) WITHIN GROUP (ORDER BY
                    extract(epoch FROM decided_at - opened_at)) AS seconds
                 FROM hive_app.approval_decisions WHERE subject=%s AND action<>'change' AND status<>'undone'
                   AND decided_at >= %s::timestamptz - interval '7 days' AND decided_at - opened_at BETWEEN '0s' AND '15 minutes'""",
                                   (user.subject, now)).fetchall()[0]["seconds"]
            publishing = conn.execute("""SELECT count(*) AS count FROM hive_app.cards WHERE publication_pending
                       AND (%s::text IS NULL OR project_slug=%s) AND (%s::int IS NULL OR review_level=%s)""",
                                      (project, project, level, level)).fetchall()[0]["count"]
            return {**summary, "typical_decision_seconds": typical, "publishing": publishing,
                    "groups": [{"group": g, "tasks": rows} for g, rows in groups.items() if rows]}

    @staticmethod
    def _marks(row: DictRow) -> list:
        marks: list = []
        if row["blind_kind"]:
            marks.append(BLIND)
        elif row["proposed_type"] in SHARED or row.get("shared"):
            marks.append("Shared layer")
        if row["asked_at"]:
            marks.append({"state": "Waiting for clarification", "card_content_asked": row["asked"],
                          "asked_at": row["asked_at"]})
        return marks

    def _card(self, conn: Connection[DictRow], user: Identity, card_id: str) -> tuple[DictRow, list[DictRow]]:
        roles = self._roles(conn, user)
        queue = self.waiting_queue(conn)
        row = next((r for r in queue if r["id"] == card_id and self.eligible(r, roles, user)), None)
        if row is None:
            raise ValueError(UNAVAILABLE)
        peers = [r for r in queue if r["project_slug"] == row["project_slug"] and self.eligible(r, roles, user)]
        self._prepare(conn, peers)
        return row, peers

    @staticmethod
    def _related(conn: Connection[DictRow], row: DictRow) -> DictRow | None:
        return current(conn, row["project_slug"], row["replaces"]) if row["replaces"] else None

    @staticmethod
    def _people(conn: Connection[DictRow], row: DictRow, target: DictRow | None) -> list[dict]:
        people = {}
        for card in (row, target):
            if not card or not (subject := card["submitted_by"]) or subject in people:
                continue
            seen = conn.execute("SELECT verified_email FROM hive_app.seen_people WHERE subject=%s", (subject,)).fetchone()
            people[subject] = {"submitter_id": subject, "card_content_display_name": card["display_author"] or subject,
                               "card_content_verified_email": seen["verified_email"] if seen else card["submitter_email"]}
        return list(people.values())

    def card(self, user: Identity, card_id: str, offset: int = 0) -> dict:
        checks = draft = None
        with self._scope(user) as conn:
            now = clock(conn)
            row, peers = self._card(conn, user, card_id)
            blind, audit = bool(row["blind_kind"]), row["blind_kind"] == "audit"
            output = row["checker_output"] if not blind else None
            self._send(conn, user, row, now, "card", bool(output))
            reply = {"card_id": card_id, "version": self._token(row, user, now), "level": row["review_level"],
                     "card_content": render_card(row, hide_type=blind) if blind else row["body"],
                     "defaults": {"project": row["project_slug"], "since": row["since"],
                                  **({} if blind else {"type": row["proposed_type"], "replaces": row["replaces"]})},
                     "marks": self._marks(row)}
            if audit:
                reply["audit_questions"] = ["type", "project", "faithful", "findings"]
                return reply
            key = (row["project_slug"], card_id)
            reply["approval_trail"] = conn.execute("""SELECT level,display_name,action,status,reason,
                decided_at,take_effect_at,undone_at,opened_at,assistant_client,confirmation,blind,defaults
                FROM hive_app.approval_decisions WHERE project_slug=%s AND card_id=%s ORDER BY decided_at""", key).fetchall()
            reply["clarification"] = conn.execute("""SELECT reviewer,asked AS card_content_asked,asked_at
                FROM hive_app.review_clarifications WHERE project_slug=%s AND card_id=%s ORDER BY asked_at""", key).fetchall()
            if blind:
                # Prior approval defaults may themselves carry the answer being labeled.
                reply.pop("approval_trail")
                reply["submitters"] = self._people(conn, row, None)
                return reply
            target = self._related(conn, row)
            reply["submitters"] = self._people(conn, row, target)
            reply["rule_checks"] = [{"kind": f, "description": FINDINGS[f]} for f in row["rule_findings"]]
            reply["group_members"] = [r["id"] for r in peers if not r["blind_kind"] and self._key(r) == self._key(row)]
            reply["publication_error"] = row["publication_error"]
            if row["proposed_type"] == "change":
                reply["card_content_change"] = changes.page(conn, row, offset)
            if row["proposed_type"] == "course":
                reply["card_content_course"] = courses.page(conn, row, offset)
                draft = row["course"], corpus_checks.snapshot(conn, row["project_slug"])
            if not blind and (edits := self._edits(conn, row, target, now)):
                checks = corpus_checks.snapshot(conn, row["project_slug"]), edits, row["project_slug"]
            if output:
                reply["card_content_checker_output"] = output
            if target and not target["blind_kind"]:
                self._send(conn, user, target, now, "evidence")
                reply["card_content_statements"] = [
                    {"card_id": r["id"], "card_content": r["body"], "card_content_submitter": r["display_author"],
                     "since": r["since"], "state": r["status"]} for r in (row, target)
                ]
        if draft:
            course, versions = draft
            reply["card_content_course"]["cards_changed_since_filing"] = courses.changed_cards(
                course, courses.overlay(self.corpus, versions))
        if checks:
            current_cards, edits, project = checks
            reply["card_content_corpus_checks"] = corpus_checks.findings(
                current_cards, edits, self.corpus, project, self.complete_history)
        return reply

    @staticmethod
    def _edits(conn: Connection[DictRow], row: DictRow, target: DictRow | None,
               now: datetime) -> dict[str, str]:
        """The card files that publishing this card would write, or none while it cannot be told."""
        if row["proposed_type"] == "course":
            return {}  # A course writes no card; its own checks run on its draft.
        if row["proposed_type"] == "change":
            return {edit["card_id"]: edit["content"] for edit in row["edits"]}
        try:
            return note_versions(row, target, now.date())
        except ValueError:
            return {}  # A rule check already blocks the card and says why.

    def clarify(self, user: Identity, card_id: str, version: str, asked: list[str]) -> dict:
        with self._scope(user) as conn:
            now = clock(conn)
            row, _ = self._card(conn, user, card_id)
            self._verify(row, user, version, now)
            if row["blind_kind"] == "audit":
                raise ValueError(UNAVAILABLE)
            people = {p["submitter_id"]: p["card_content_display_name"] for p in self._people(
                conn, row, None if row["blind_kind"] else self._related(conn, row))}
            if not asked or len(set(asked)) != len(asked) or not set(asked) <= people.keys():
                raise ValueError("Name only the submitters listed in the card reply.")
            names = [{"submitter_id": subject, "card_content_display_name": people[subject]} for subject in asked]
            conn.execute("INSERT INTO hive_app.review_clarifications VALUES (%s,%s,%s,%s,%s,%s)",
                         (row["project_slug"], card_id, row["review_level"], now, user.subject, Jsonb(names)))
            conn.execute("UPDATE hive_app.cards SET review_revision=review_revision+1 WHERE project_slug=%s AND id=%s",
                         (row["project_slug"], card_id))
            return {"state": "Waiting for clarification", "card_content_asked": names, "asked_at": now}

    def _options(self, conn: Connection[DictRow], row: DictRow, item: Decision, roles: set[str]) -> dict:
        if row["blind_kind"] == "audit":
            raise ValueError(UNAVAILABLE)
        if row["proposed_type"] in WHOLE and (
                item.action == "approve_and_replace"
                or any(v is not None for v in (item.project, item.type, item.product, item.replaces))):
            raise ValueError(f"Approve or decline a {row['proposed_type']}. Only its private data "
                             "finding can be changed.")
        if item.action == "decline":
            if not item.reason or any(v is not None for v in (item.project, item.type, item.product, item.replaces, item.wrong_findings)):
                raise ValueError("Decline requires exactly one fixed reason and no default changes.")
        elif item.reason is not None or (item.wrong_findings is not None and item.action != "change"):
            raise ValueError("Those fields are not valid for this action.")
        if item.action == "change" and not any(v is not None for v in (item.project, item.type, item.product, item.replaces, item.wrong_findings)):
            raise ValueError("Name at least one default or finding to change.")
        if item.action == "approve_and_replace" and not item.replaces:
            raise ValueError("Name the current card to replace.")
        if item.action == "approve" and item.replaces is not None:
            raise ValueError("Use approve_and_replace or change to change the replacement.")
        project = item.project or row["project_slug"]
        proposed_type = item.type or row["proposed_type"]
        replaces = (item.replaces or None) if item.replaces is not None else row["replaces"]
        route = row["approval_route"]
        reroute = project != row["project_slug"] or (proposed_type in SHARED and row["proposed_type"] not in SHARED)
        if reroute:
            self.store._require_project(conn, project)
            if project != row["project_slug"]:
                route = self.store._approval_route(conn, project).obj
            if item.action != "change" and (row["review_level"] != 1 or route[0]["name"] not in roles):
                raise ValueError("Change the route first, then reopen the card at level 1.")
        cleared = row["cleared_findings"]
        if item.wrong_findings is not None:
            if (row["blind_kind"] or item.wrong_findings != ["private_data"]
                    or "private_data" not in row["rule_findings"]):
                raise ValueError("No such finding can be cleared on this card.")
            cleared = [*cleared, private_marker(row)]
        if item.action != "decline":
            if replaces and (item.replaces is not None or proposed_type not in SHARED) and not current(conn, project, replaces):
                raise ValueError("The replacement must be a current card of that project.")
            check = check_card(dict(row, project_slug=project, proposed_type=proposed_type,
                                    replaces=replaces, cleared_findings=cleared), product=item.product)
            if item.action != "change" and check:
                raise ValueError("This card cannot be approved as submitted." if row["blind_kind"] else
                                 "Resolve the blocking rule checks before approving this card.")
        return {"project": project, "type": proposed_type, "product": item.product, "replaces": replaces, "route": route,
                "reroute": reroute, "cleared_findings": cleared,
                "since": row["since"].isoformat() if row["since"] else None}

    def decisions(self, user: Identity, items: list[Decision], confirmation: Path | None, *, batch: bool = False) -> dict:
        if not 1 <= len(items) <= (25 if batch else 1) or len({item.card_id for item in items}) != len(items):
            raise ValueError("Name each card exactly once (at most 25 in a batch).")
        with self._scope(user) as conn:
            now = clock(conn)
            roles = self._roles(conn, user)
            queue = [r for r in self.waiting_queue(conn) if self.eligible(r, roles, user)]
            self._prepare(conn, queue)
            by_id = {r["id"]: r for r in queue}
            chosen = []
            for item in items:
                if (row := by_id.get(item.card_id)) is None:
                    raise ValueError(UNAVAILABLE)
                self._verify(row, user, item.version, now)
                chosen.append((row, item, self._options(conn, row, item, roles)))
            if batch:
                self._check_batch(chosen, queue)
            if confirmation is None:
                return {}  # Preflight. Verify again after a human answer, in a new transaction.
            decision_id = uuid4().hex
            effect = now + HOLD
            for row, item, options in chosen:
                sent = conn.execute("""SELECT max(sent_at) FILTER (WHERE kind='card' AND level=%s AND revision=%s)
                        AS opened, coalesce(bool_or(checker_output),false) AS exposed
                     FROM hive_app.review_sends WHERE project_slug=%s AND card_id=%s AND subject=%s""",
                                    (row["review_level"], row["review_revision"], row["project_slug"], item.card_id,
                                     user.subject)).fetchall()[0]
                conn.execute("""INSERT INTO hive_app.approval_decisions
                    (decision_id,project_slug,card_id,subject,display_name,level,action,decided_at,status,
                    take_effect_at,opened_at,level_since,first_pull_at,assistant_client,confirmation,blind,
                    reason,defaults,clarification_at,batch_count)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                             (decision_id, row["project_slug"], item.card_id, user.subject, user.display_name or user.subject,
                              row["review_level"], item.action, now, "held", effect,
                              sent["opened"], row["entered_at"], row["first_pull_at"], user.platform or "connector", confirmation,
                              bool(row["blind_kind"] and not sent["exposed"] and item.action != "change"), item.reason,
                              Jsonb(options), row["asked_at"], len(items)))
            return {"decision_id": decision_id, "level": chosen[0][0]["review_level"],
                    "card_content_reviewer": user.display_name or user.subject, "confirmation": confirmation,
                    "takes_effect_at": effect,
                    "decisions": [{"card_id": i.card_id, "action": i.action, "reason": i.reason} for i in items]}

    def _check_batch(self, chosen: list[tuple[DictRow, Decision, dict]], queue: list[DictRow]) -> None:
        if len({r["review_level"] for r, _, _ in chosen}) != 1 or any(
            r["blind_kind"] or r["proposed_type"] in WHOLE or i.action not in ("approve", "decline") or i.project or i.type or i.product
            or (i.action == "approve" and r["group"] != READY) for r, i, _ in chosen
        ):
            raise ValueError("Batch only non-blind cards at one level; only ready cards can be approved.")
        members = Counter(self._key(r) for r in queue if not r["blind_kind"])
        for key in {self._key(r) for r, _, _ in chosen if members[self._key(r)] > 1}:
            selections = [i for r, i, _ in chosen if self._key(r) == key]
            approved = sum(i.action == "approve" for i in selections)
            reasons = {i.reason for i in selections if i.action == "decline"}
            if approved > 1 or (approved and reasons != {"already_known"}) or len(reasons) > 1 or len(selections) != members[key]:
                raise ValueError("Name every card in the group; keep one and decline the rest as already known, or decline all alike.")

    @staticmethod
    def apply_defaults(conn: Connection[DictRow], row: DictRow, options: dict, now: datetime, *,
                       change_only: bool = False) -> None:
        key = (row["project_slug"], row["id"])
        reroute = options["reroute"]
        if reroute and change_only:
            conn.execute("""UPDATE hive_app.approval_decisions SET status='rerouted'
                         WHERE project_slug=%s AND card_id=%s AND status='applied'""", key)
        updated = dict(row, project_slug=options["project"], proposed_type=options["type"], replaces=options["replaces"])
        # A change's or course's body lists its files; it is not a card file with a header.
        body = (row["body"] if row["proposed_type"] in WHOLE
                else render_card(updated, product=options.get("product")))
        conn.execute("""UPDATE hive_app.cards SET project_slug=%s, proposed_type=%s, replaces=%s, body=%s,
            approval_route=%s, review_level=%s, level_since=%s, first_pull_at=%s, cleared_findings=%s,
            checker_output=NULL, publication_error=NULL
            WHERE project_slug=%s AND id=%s""",
                     (options["project"], options["type"], options["replaces"], body, Jsonb(options["route"]),
                      1 if reroute else row["review_level"], now if reroute else row["level_since"],
                      None if reroute else row["first_pull_at"], options["cleared_findings"], *key))

    def undo(self, user: Identity, decision_id: str) -> dict:
        with self._scope(user) as conn:
            now = clock(conn)
            decisions = conn.execute("""SELECT * FROM hive_app.approval_decisions
                       WHERE decision_id=%s AND subject=%s""", (decision_id, user.subject)).fetchall()
            if not decisions or len(decisions) != decisions[0]["batch_count"]:
                raise ValueError("Decision not available to this reviewer.")
            if any(r["status"] != "held" or r["take_effect_at"] <= now for r in decisions):
                raise ValueError("The decision is no longer on hold. Retire a wrong published card with a newer note.")
            conn.execute("UPDATE hive_app.approval_decisions SET status='undone',undone_at=%s WHERE decision_id=%s",
                         (now, decision_id))
            conn.execute("""UPDATE hive_app.cards c SET review_revision=review_revision+1
              FROM hive_app.approval_decisions d WHERE d.decision_id=%s AND d.project_slug=c.project_slug AND d.card_id=c.id""",
                         (decision_id,))
            return {"decision_id": decision_id, "undone_at": now, "count": len(decisions)}
