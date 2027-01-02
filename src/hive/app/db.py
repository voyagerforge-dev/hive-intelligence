"""Postgres boundaries for project metadata, cards, and browser sessions."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from importlib.resources import files
from secrets import token_urlsafe
from uuid import uuid4

import psycopg
from psycopg import Connection, sql
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb

from .cards import CardType, Draft


class ProjectUnavailable(ValueError):
    """Missing and inaccessible projects are indistinguishable."""


@dataclass(frozen=True)
class Identity:
    subject: str
    groups: tuple[str, ...]
    display_name: str | None = None
    verified_email: str | None = None
    platform: str | None = None


def _digest(token: str) -> bytes:
    return sha256(token.encode()).digest()


def initialize(dsn: str, runtime_role: str) -> None:
    """Run once as the schema owner, not as the web service's login role."""
    role = sql.Identifier(runtime_role)
    with psycopg.connect(dsn, connect_timeout=3) as conn:
        for migration in ("schema.sql", "phase2.sql", "review.sql", "digest.sql", "app_pages.sql",
                          "history.sql", "courses.sql", "learning.sql"):
            conn.execute(files("hive.app").joinpath(migration).read_text(encoding="utf-8"))
        # Catch direct or inherited ownership before granting access to a web login.
        row = conn.execute(
            """
            SELECT NOT (r.rolsuper OR r.rolbypassrls OR
                        pg_has_role(r.oid, n.nspowner, 'MEMBER'))
              FROM pg_roles r CROSS JOIN pg_namespace n
             WHERE r.rolname = %s AND n.nspname = 'hive_app'
            """, (runtime_role,)
        ).fetchone()
        if not row or not row[0]:
            raise ValueError("the runtime role must exist and must not own or bypass app policies")
        for grant in (
            "GRANT USAGE ON SCHEMA hive_app TO {}",
            "GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA hive_app TO {}",
            "GRANT SELECT, INSERT ON hive_app.hives, hive_app.projects TO {}",
            "GRANT SELECT, INSERT ON hive_app.cards TO {}",
            "GRANT SELECT, INSERT ON hive_app.card_versions, hive_app.change_edits TO {}",
            "GRANT SELECT, INSERT ON hive_app.course_versions, hive_app.course_drafts TO {}",
            ("GRANT SELECT, INSERT, UPDATE, DELETE ON hive_app.learning_marks, "
             "hive_app.learning_lessons, hive_app.learning_tours, hive_app.learning_rounds, "
             "hive_app.learning_flags TO {}"),
            "GRANT INSERT ON hive_app.card_words, hive_app.retirement_requests TO {}",
            "GRANT SELECT, INSERT, DELETE ON hive_app.sessions TO {}",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON hive_app.seen_people TO {}",
            "GRANT SELECT, INSERT, UPDATE ON hive_app.digest_log, hive_app.digest_scheduler TO {}",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON hive_app.oauth_clients TO {}",
            "GRANT SELECT, INSERT, DELETE ON hive_app.oauth_codes, hive_app.oauth_spent_refresh TO {}",
            "GRANT UPDATE (expires_at) ON hive_app.oauth_codes TO {}",  # FOR UPDATE at exchange.
            "GRANT SELECT, INSERT, UPDATE, DELETE ON hive_app.oauth_grants TO {}",
            "GRANT SELECT, INSERT, UPDATE ON hive_app.approver_roles TO {}",
            "GRANT SELECT, INSERT, UPDATE, DELETE ON hive_app.approval_routes TO {}",
            "GRANT SELECT, INSERT, UPDATE ON hive_app.approval_decisions TO {}",
            "GRANT SELECT, INSERT ON hive_app.review_sends, hive_app.review_clarifications TO {}",
            "GRANT SELECT, INSERT, UPDATE ON hive_app.contributor_display TO {}",
            "GRANT UPDATE ON hive_app.cards TO {}",
            "GRANT UPDATE ON hive_app.card_words TO {}",  # Project moves cascade under the FK.
        ):
            conn.execute(sql.SQL(grant).format(role))
        # Imported here: history reads the app's Store.
        from .history import backfill
        backfill(conn)


class Store:
    def __init__(self, dsn: str, admin_group: str | None = None) -> None:
        self._dsn = dsn
        self.admin_group = admin_group

    def _connect(self) -> Connection[DictRow]:
        return psycopg.connect(self._dsn, connect_timeout=3, row_factory=dict_row)

    @staticmethod
    def _require_scoped_role(conn: Connection[DictRow]) -> None:
        # A privileged DSN must fail closed instead of silently bypassing tenant policies.
        # Membership in the owner role also permits changing schema objects, even with FORCE RLS.
        row = conn.execute(
            """
            SELECT row_security_active('hive_app.projects') AND
                   row_security_active('hive_app.hives') AND
                   row_security_active('hive_app.cards') AND
                   NOT pg_has_role(nspowner, 'MEMBER') AS safe
              FROM pg_namespace WHERE nspname = 'hive_app'
            """
        ).fetchone()
        if not row or not row["safe"]:
            raise psycopg.OperationalError("Hive app requires an initialized, unprivileged role")

    @contextmanager
    def auth_transaction(self) -> Iterator[Connection[DictRow]]:
        with self._connect() as conn:
            self._require_scoped_role(conn)
            yield conn

    @staticmethod
    def see_person(conn: Connection[DictRow], identity: Identity, *, proxy: bool = False) -> None:
        conn.execute(
            """INSERT INTO hive_app.seen_people (subject, display_name, verified_email, groups, groups_read_at)
               VALUES (%s, %s, %s, %s, statement_timestamp())
               ON CONFLICT (subject) DO UPDATE SET
                 display_name = COALESCE(EXCLUDED.display_name, seen_people.display_name),
                 verified_email = CASE WHEN %s THEN COALESCE(EXCLUDED.verified_email, seen_people.verified_email)
                                       ELSE EXCLUDED.verified_email END,
                 groups = EXCLUDED.groups, groups_read_at = EXCLUDED.groups_read_at,
                 last_seen_at = EXCLUDED.groups_read_at
               WHERE seen_people.groups_read_at <= EXCLUDED.groups_read_at""",
            (identity.subject, identity.display_name, identity.verified_email, Jsonb(identity.groups), proxy),
        )

    def see_proxy_person(self, identity: Identity) -> None:
        with self.auth_transaction() as conn:
            self.see_person(conn, identity, proxy=True)

    def check(self) -> None:
        with self._connect() as conn:
            self._require_scoped_role(conn)
            conn.execute("SELECT token_hash FROM hive_app.sessions LIMIT 0")

    @contextmanager
    def scope(self, identity: Identity, *, manage: bool = False) -> Iterator[Connection[DictRow]]:
        """Use only verified groups, local to the transaction. Missing scope denies all reads."""
        with self._connect() as conn:
            self._require_scoped_role(conn)
            conn.execute(
                "SELECT set_config('hive_app.groups', %s::jsonb::text, true), "
                "set_config('hive_app.manage_projects', %s, true), "
                "set_config('hive_app.subject', %s, true), set_config('hive_app.admin_group', %s, true)",
                (Jsonb(identity.groups), "yes" if manage else "no", identity.subject, self.admin_group or ""),
            )
            yield conn

    def projects(self, identity: Identity, *, manage: bool = False) -> list[DictRow]:
        with self.scope(identity, manage=manage) as conn:
            columns = sql.SQL("slug, name, hive_name, sign_in_group" if manage
                              else "slug, name, hive_name")
            return conn.execute(sql.SQL(
                "SELECT {} FROM hive_app.projects ORDER BY lower(name), slug"
            ).format(columns)).fetchall()

    def add_project(self, identity: Identity, *, slug: str, name: str,
                    hive_name: str, sign_in_group: str) -> None:
        # Called only after checking the administrator group and the form token.
        with self.scope(identity, manage=True) as conn:
            conn.execute("INSERT INTO hive_app.hives (name) VALUES (%s) ON CONFLICT DO NOTHING",
                         (hive_name,))
            conn.execute(
                "INSERT INTO hive_app.projects (slug, name, hive_name, sign_in_group) "
                "VALUES (%s, %s, %s, %s)", (slug, name, hive_name, sign_in_group)
            )

    @staticmethod
    def _require_project(conn: Connection[DictRow], project: str) -> None:
        if conn.execute("SELECT 1 FROM hive_app.projects WHERE slug = %s", (project,)
                        ).fetchone() is None:
            raise ProjectUnavailable("Project not available to this account.")

    def approval_settings(self, user: Identity) -> tuple[list[DictRow], dict[str, list[str]]]:
        with self.scope(user, manage=True) as conn:
            roles = conn.execute("SELECT * FROM hive_app.approver_roles ORDER BY lower(name), name").fetchall()
            routes = conn.execute("SELECT route_key, roles FROM hive_app.approval_routes").fetchall()
        default_role = {"name": "Administrator", "sign_in_group": self.admin_group}
        return [default_role, *roles], {row["route_key"]: row["roles"] for row in routes}

    def save_role(self, user: Identity, name: str, group: str) -> None:
        with self.scope(user, manage=True) as conn:
            conn.execute("""INSERT INTO hive_app.approver_roles VALUES (%s, %s)
                            ON CONFLICT (name) DO UPDATE SET sign_in_group = EXCLUDED.sign_in_group""",
                         (name, group))

    def save_approval_route(self, user: Identity, project: str, roles: list[str]) -> None:
        with self.scope(user, manage=True) as conn:
            if project:
                self._require_project(conn, project)
                if not roles:
                    conn.execute("DELETE FROM hive_app.approval_routes WHERE route_key = %s", (project,))
                    return
            self._check_roles(conn, roles)
            conn.execute("""INSERT INTO hive_app.approval_routes VALUES (%s, %s)
                            ON CONFLICT (route_key) DO UPDATE SET roles = EXCLUDED.roles""", (project, roles))

    def _check_roles(self, conn: Connection[DictRow], roles: list[str]) -> None:
        known = {row["name"] for row in conn.execute(
            "SELECT name FROM hive_app.approver_roles WHERE name = ANY(%s)", (roles,),
        )}
        if not 1 <= len(roles) <= 4 or any(name != "Administrator" and name not in known for name in roles):
            raise ValueError("Choose one to four approver roles in order.")

    def _approval_route(self, conn: Connection[DictRow], project: str) -> Jsonb:
        # Approval route extension point: the level list is fixed at intake; groups resolve when read.
        row = conn.execute("""SELECT roles FROM hive_app.approval_routes WHERE route_key IN ('', %s)
                              ORDER BY (route_key = %s) DESC LIMIT 1""", (project, project)).fetchone()
        roles = row["roles"] if row else ["Administrator"]
        self._check_roles(conn, roles)
        return Jsonb([{"name": name} for name in roles])

    def check_draft(self, identity: Identity, draft: Draft) -> None:
        """Refuse a draft file_draft would refuse, without filing it."""
        with self.scope(identity) as conn:
            self._check_draft(conn, draft, legacy=False)

    def _check_draft(self, conn: Connection[DictRow], draft: Draft, *, legacy: bool) -> Jsonb:
        self._require_project(conn, draft.project)
        if not legacy and draft.replaces and draft.proposed_type in (CardType.MEMORY, CardType.ISSUE):
            current = conn.execute(
                """SELECT 1 FROM hive_app.cards WHERE project_slug = %s AND (id = %s OR published_id = %s)
                      AND status = 'approved'
                      AND (since IS NULL OR since <= (now() AT TIME ZONE 'UTC')::date)
                      AND (until IS NULL OR until > (now() AT TIME ZONE 'UTC')::date)""",
                (draft.project, draft.replaces, draft.replaces),
            ).fetchone()
            if current is None:
                raise ValueError("supersedes must name a current card in this project.")
        return self._approval_route(conn, draft.project)

    def file_draft(self, identity: Identity, draft: Draft, words: str, *,
                   display_author: str | None = None, legacy_content: str | None = None) -> str:
        card_id = uuid4().hex
        with self.scope(identity) as conn:
            route = self._check_draft(conn, draft, legacy=legacy_content is not None)
            conn.execute(
                """INSERT INTO hive_app.cards
                   (project_slug, id, title, body, proposed_type, summary, topics,
                    since, related, replaces, submitted_by, display_author, legacy_content, approval_route,
                    submitter_email)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (draft.project, card_id, draft.title, draft.card, draft.proposed_type, draft.summary,
                 list(draft.topics), draft.since, list(draft.related), draft.replaces,
                 identity.subject, display_author or identity.subject, legacy_content,
                 route, identity.verified_email),
            )
            conn.execute("INSERT INTO hive_app.card_words VALUES (%s, %s, %s)",
                         (draft.project, card_id, words))
        return card_id

    def my_cards(self, identity: Identity, project: str | None, limit: int) -> list[DictRow]:
        with self.scope(identity) as conn:
            if project is not None:
                self._require_project(conn, project)
            return conn.execute(
                """SELECT id, project_slug AS project, proposed_type, title, status, decline_reason
                     FROM hive_app.cards WHERE submitted_by = %s
                      AND (%s::text IS NULL OR project_slug = %s)
                    ORDER BY created_at DESC, id LIMIT %s""",
                (identity.subject, project, project, limit),
            ).fetchall()

    def project_state(self, identity: Identity, project: str) -> tuple[list[DictRow], list[str]]:
        with self.scope(identity) as conn:
            self._require_project(conn, project)
            current = conn.execute(
                """SELECT COALESCE(published_id, id) AS id, title, summary, topics, proposed_type, since, related, replaces,
                          body AS card
                     FROM hive_app.cards WHERE project_slug = %s AND status = 'approved'
                      AND (since IS NULL OR since <= (now() AT TIME ZONE 'UTC')::date)
                      AND (until IS NULL OR until > (now() AT TIME ZONE 'UTC')::date)
                    ORDER BY since DESC NULLS LAST, id""", (project,),
            ).fetchall()
            topics = conn.execute(
                """SELECT DISTINCT unnest(topics) AS topic FROM hive_app.cards
                    WHERE project_slug = %s AND status IN ('draft', 'approved') ORDER BY topic""",
                (project,),
            ).fetchall()
        return current, [row["topic"] for row in topics]

    def pending(self, identity: Identity, project: str | None, *, limit: int,
                kind: str = "", exclude_corrections: bool = False) -> list[DictRow]:
        with self.scope(identity) as conn:
            return conn.execute(
                """SELECT id, project_slug, title, summary, body, proposed_type, topics, since,
                          created_at, display_author, legacy_content
                     FROM hive_app.cards WHERE status = 'draft' AND proposed_type IS NOT NULL AND blind_kind IS NULL
                      AND proposed_type NOT IN ('change', 'course')
                      AND (%s::text IS NULL OR project_slug = %s)
                      AND (%s = '' OR proposed_type = %s)
                      AND (NOT %s OR proposed_type <> 'correction')
                    ORDER BY created_at DESC, id LIMIT %s""",
                (project, project, kind, kind, exclude_corrections, limit),
            ).fetchall()

    def note(self, identity: Identity, card_id: str) -> DictRow | None:
        with self.scope(identity) as conn:
            # Deep links never broaden the project membership boundary.
            note = conn.execute(
                "SELECT project_slug, title, body, status, display_author, approval_route, review_level, decline_reason, "
                "submitted_by, hive_app.reviewer(approval_route) AS is_reviewer FROM hive_app.cards WHERE id = %s "
                "AND proposed_type IS NOT NULL AND (blind_kind IS NULL OR status <> 'draft')", (card_id,),
            ).fetchone()
            if note is not None:
                groups = {"Administrator": self.admin_group} | {row["name"]: row["sign_in_group"] for row in
                    conn.execute("SELECT name, sign_in_group FROM hive_app.approver_roles")}
                note["approval_route"] = [{"name": level["name"], "sign_in_group": groups.get(level["name"])}
                                          for level in note["approval_route"]]
                note["approval_trail"] = conn.execute(
                    """SELECT level, display_name, action, status, decided_at, undone_at
                         FROM hive_app.approval_decisions WHERE project_slug = %s AND card_id = %s
                        ORDER BY level, decided_at""", (note["project_slug"], card_id),
                ).fetchall()
                note["clarifications"] = conn.execute(
                    """SELECT level, asked, asked_at FROM hive_app.review_clarifications
                        WHERE project_slug = %s AND card_id = %s ORDER BY asked_at""",
                    (note["project_slug"], card_id),
                ).fetchall() if note["is_reviewer"] or note["submitted_by"] == identity.subject else []
            return note

    def request_retirement(self, identity: Identity, project: str, card_id: str, reason: str) -> str:
        if not reason.strip() or len(reason) > 6000 or "\x00" in reason:
            raise ValueError("Give a reason for the retirement (at most 6000 characters).")
        request_id = uuid4().hex
        with self.scope(identity) as conn:
            self._require_project(conn, project)
            conn.execute(
                "INSERT INTO hive_app.retirement_requests "
                "(id, project_slug, card_id, submitted_by, reason, approval_route) VALUES (%s,%s,%s,%s,%s,%s)",
                (request_id, project, card_id, identity.subject, reason, self._approval_route(conn, project)),
            )
        return request_id

    def start_session(self, identity: Identity, seconds: int) -> str:
        token = token_urlsafe(32)
        with self._connect() as conn:
            self._require_scoped_role(conn)
            conn.execute("DELETE FROM hive_app.sessions WHERE expires_at <= now()")
            self.see_person(conn, identity)
            conn.execute(
                "INSERT INTO hive_app.sessions (token_hash, subject, groups, expires_at) "
                "VALUES (%s, %s, %s, now() + make_interval(secs => %s))",
                (_digest(token), identity.subject, Jsonb(identity.groups), seconds),
            )
        return token

    def identity(self, token: str) -> Identity | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT subject, groups FROM hive_app.sessions WHERE token_hash = %s "
                "AND expires_at > now()", (_digest(token),)
            ).fetchone()
        return Identity(row["subject"], tuple(row["groups"])) if row else None

    def end_session(self, token: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM hive_app.sessions WHERE token_hash = %s", (_digest(token),))
