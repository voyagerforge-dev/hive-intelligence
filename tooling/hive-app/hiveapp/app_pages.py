"""Read models for the signed-in app. The connector and worker own review writes."""

from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from statistics import median

from psycopg import Connection
from psycopg.rows import DictRow

from .db import Identity, Store
from .review import Review, age, clock

HISTORY_PAGE = 50
DECLINE_LABELS = {
    "already_known": "Already known",
    "not_correct": "Not correct",
    "too_vague": "Too vague",
    "not_for_the_hive": "Not for the Hive",
}


def decline_label(reason: str) -> str:
    return DECLINE_LABELS.get(reason, reason)


def contributor_key(subject: str | None) -> str | None:
    return sha256(subject.encode()).hexdigest() if subject else None


def duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "Not available"
    whole_seconds = int(seconds)
    if whole_seconds < 60:
        return f"{whole_seconds}s"
    minutes, remainder = divmod(whole_seconds, 60)
    if minutes < 60:
        return f"{minutes}m" + (f" {remainder}s" if remainder else "")
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h" + (f" {minutes}m" if minutes else "")
    days, hours = divmod(hours, 24)
    return f"{days}d" + (f" {hours}h" if hours else "")


def contributor_display(conn: Connection[DictRow]) -> bool:
    row = conn.execute("SELECT enabled FROM hive_app.contributor_display").fetchone()
    return row is None or bool(row["enabled"])


def set_contributor_display(store: Store, user: Identity, enabled: bool) -> None:
    with store.scope(user, manage=True) as conn:
        conn.execute("""INSERT INTO hive_app.contributor_display (enabled) VALUES (%s)
                        ON CONFLICT (singleton) DO UPDATE SET enabled=EXCLUDED.enabled""", (enabled,))


def visible_queue(queue: list[DictRow]) -> list[DictRow]:
    # Undecided blind cards stay in the assistant, which strips prior decisions and checker output.
    return [row for row in queue if not row["blind_kind"]]


def notes(store: Store, user: Identity, project: str | None, level: int | None,
          clarification: bool) -> dict:
    with store.scope(user) as conn:
        now = clock(conn)
        waiting = visible_queue(Review.waiting_queue(conn, project))
        declined = conn.execute("""SELECT id, title, project_slug, display_author, submitted_by, decline_reason,
                   hive_app.reviewer(approval_route) AS is_reviewer
              FROM hive_app.cards WHERE status='declined' AND (%s::text IS NULL OR project_slug=%s)
             ORDER BY created_at DESC, id""", (project, project)).fetchall()
        for row in waiting:
            row["age"] = age(now, row["entered_at"])
        return {"waiting": [row for row in waiting if (level is None or row["review_level"] == level)
                            and (not clarification or row["asked_at"] is not None)],
                "declined": [] if level or clarification else declined,
                "show_contributors": contributor_display(conn)}


def member_projects(conn: Connection[DictRow], project: str | None) -> list[str]:
    return [row["slug"] for row in conn.execute(
        "SELECT slug FROM hive_app.projects WHERE %s::text IS NULL OR slug = %s ORDER BY slug", (project, project),
    )]


def reviewers_reached(conn: Connection[DictRow], queue: list[DictRow], now: datetime,
                      admin_group: str | None, projects: list[str]) -> dict | None:
    day = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    if day.weekday() >= 5:
        return None
    end = day + timedelta(days=1)
    project_groups = {r["slug"]: r["sign_in_group"] for r in conn.execute(
        "SELECT slug, sign_in_group FROM hive_app.projects WHERE slug = ANY(%s)", (projects,),
    )}
    role_groups = {r["name"]: r["sign_in_group"] for r in conn.execute(
        "SELECT name, sign_in_group FROM hive_app.approver_roles",
    )} | {"Administrator": admin_group}
    by_group = defaultdict(list)
    for row in queue:
        by_group[project_groups[row["project_slug"]]].append(row)
    decided = {r["subject"] for r in conn.execute(
        """SELECT DISTINCT subject FROM hive_app.approval_decisions
            WHERE project_slug = ANY(%s) AND action <> 'change' AND decided_at >= %s AND decided_at < %s""",
        (projects, day, end))}
    emailed = {r["subject"] for r in conn.execute(
        "SELECT subject FROM hive_app.digest_log WHERE sent_at >= %s AND sent_at < %s", (day, end))}
    pulled = digest_only = unreached = 0
    for person in conn.execute("""SELECT subject, groups, last_pull_at FROM hive_app.seen_people
                                   WHERE groups ?| %s""", (sorted(set(project_groups.values())),)):
        user = Identity(person["subject"], tuple(person["groups"]))
        roles = {name for name, group in role_groups.items() if group in user.groups}
        waiting = any(Review.eligible(row, roles, user) for group in user.groups for row in by_group.get(group, ()))
        if waiting or person["subject"] in decided:
            last = person["last_pull_at"]
            if last and day <= last < end:
                pulled += 1
            elif person["subject"] in emailed:
                digest_only += 1
            else:
                unreached += 1
    return {"pulled": pulled, "digest_only": digest_only, "unreached": unreached, "day": day.date()}


def overview(store: Store, user: Identity, project: str | None) -> dict:
    with store.scope(user) as conn:
        projects = member_projects(conn, project)
        conn.execute("SELECT set_config('hive_app.review_worker', 'yes', true)")
        now = clock(conn)
        today = now.astimezone(UTC).date()
        start = today - timedelta(days=6)
        queue = [row for row in Review.waiting_queue(conn, project) if row["project_slug"] in projects]
        summary = Review.waiting_summary(now, queue, {row["review_level"] for row in queue})
        recorded = decision_rows(conn, projects, start=start)
        daily = {start + timedelta(days=i): [0, 0] for i in range(7)}
        typical: list[float] = []
        interrupted = 0
        by_level: dict[int, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
        for row in recorded:
            if row["action"] == "change" or row["status"] == "undone":
                continue
            level = by_level[row["level"]]
            if row["status"] == "applied":
                counts = daily.get(row["day"])
                if counts is not None:
                    counts[row["action"] == "decline"] += 1
                for column in ("wait_seconds", "unpaused_seconds", "reach_seconds", "after_reach_seconds"):
                    if row[column] is not None:
                        level[column].append(row[column])
            if row["seconds"] is not None:
                if row["seconds"] > 900:
                    interrupted += 1
                elif row["seconds"] >= 0:
                    typical.append(row["seconds"])
                    level["seconds"].append(row["seconds"])
        levels = {row["level"]: row for row in summary["by_level"]}
        for level_number, values in by_level.items():
            levels.setdefault(level_number, {"level": level_number, "waiting": 0, "oldest_age": None}).update(
                {column: median(times) for column, times in values.items()},
            )
        current_cards = conn.execute("""SELECT p.slug, p.name, count(c.id) AS current_cards
            FROM hive_app.projects p LEFT JOIN hive_app.cards c ON c.project_slug=p.slug AND c.status='approved'
               AND (c.since IS NULL OR c.since <= %s) AND (c.until IS NULL OR c.until > %s)
            WHERE p.slug=ANY(%s) GROUP BY p.slug, p.name ORDER BY lower(p.name), p.slug""",
                                (today, today, projects)).fetchall()
        requests = conn.execute("""SELECT count(*) AS total, count(resolved.decided_at) AS decided,
                 percentile_cont(.5) WITHIN GROUP (ORDER BY extract(epoch FROM resolved.decided_at - a.asked_at)) AS seconds
              FROM hive_app.review_clarifications a JOIN hive_app.cards c ON (c.project_slug,c.id)=(a.project_slug,a.card_id)
              LEFT JOIN LATERAL (SELECT d.decided_at FROM hive_app.approval_decisions d
                  WHERE (d.project_slug,d.card_id,d.level)=(a.project_slug,a.card_id,a.level)
                    AND d.status='applied' AND d.action<>'change' AND d.decided_at>=a.asked_at
                  ORDER BY d.decided_at LIMIT 1) resolved ON true
             WHERE a.asked_at >= %s::date::timestamp AT TIME ZONE 'UTC'
               AND (c.blind_kind IS NULL OR c.status<>'draft') AND a.project_slug=ANY(%s)""",
                                (start, projects)).fetchone()
        return {"summary": summary, "daily": daily, "typical": median(typical) if typical else None,
                "interrupted": interrupted, "levels": sorted(levels.values(), key=lambda row: row["level"]),
                "current_cards": current_cards, "requests": requests,
                "reach": reviewers_reached(conn, queue, now, store.admin_group, projects),
                "show_contributors": contributor_display(conn)}


def decisions(store: Store, user: Identity, project: str | None, *, day: date | None, slowest: bool,
              page: int) -> list[DictRow]:
    with store.scope(user) as conn:
        return decision_rows(conn, member_projects(conn, project), day=day, slowest=slowest, page=page)


def decision_rows(conn: Connection[DictRow], projects: list[str], *, start: date | None = None,
                  day: date | None = None, slowest: bool = False, page: int | None = None) -> list[DictRow]:
    return conn.execute("""SELECT d.card_id, d.project_slug, c.title, c.status AS card_status,
               d.level, d.display_name, d.decided_at, d.action, d.status, d.blind, d.assistant_client, d.confirmation,
               d.clarification_at, d.batch_count, (d.decided_at AT TIME ZONE 'UTC')::date AS day,
               extract(epoch FROM d.decided_at-d.opened_at)::float AS seconds,
               extract(epoch FROM d.decided_at-d.level_since)::float AS wait_seconds,
               extract(epoch FROM LEAST(d.decided_at,COALESCE((SELECT min(q.asked_at) FROM hive_app.review_clarifications q
                   WHERE (q.project_slug,q.card_id,q.level)=(d.project_slug,d.card_id,d.level)
                     AND q.asked_at>=d.level_since),d.clarification_at))-d.level_since)::float AS unpaused_seconds,
               extract(epoch FROM d.first_pull_at-d.level_since)::float AS reach_seconds,
               extract(epoch FROM d.decided_at-d.first_pull_at)::float AS after_reach_seconds
          FROM hive_app.approval_decisions d JOIN hive_app.cards c ON (c.project_slug,c.id)=(d.project_slug,d.card_id)
         WHERE (c.blind_kind IS NULL OR c.status<>'draft') AND d.project_slug=ANY(%s)
           AND (%s::date IS NULL OR d.decided_at >= %s::date::timestamp AT TIME ZONE 'UTC')
           AND (%s::date IS NULL OR ((d.decided_at AT TIME ZONE 'UTC')::date=%s AND d.status='applied' AND d.action<>'change'))
         ORDER BY CASE WHEN %s THEN extract(epoch FROM d.decided_at-d.opened_at) END DESC NULLS LAST,
                  d.decided_at DESC, d.decision_id, d.card_id LIMIT %s OFFSET %s""",
                        (projects, start, start, day, day, slowest,
                         None if page is None else HISTORY_PAGE + 1, 0 if page is None else (page - 1) * HISTORY_PAGE),
                        ).fetchall()


def contributors(store: Store, user: Identity, project: str | None, days: int,
                 person: str | None = None) -> dict | None:
    with store.scope(user) as conn:
        if not contributor_display(conn):
            return None
        start = clock(conn).astimezone(UTC).date() - timedelta(days=days - 1)
        cards = conn.execute("""SELECT c.id, c.project_slug, c.title, c.status, c.created_at, c.decline_reason,
                   c.submitted_by, c.display_author, p.name AS project_name, d.decided_at,
                   COALESCE(d.decided_at, c.created_at) >= %s::date::timestamp AT TIME ZONE 'UTC' AS in_period
            FROM hive_app.cards c JOIN hive_app.projects p ON p.slug=c.project_slug
            LEFT JOIN hive_app.approval_decisions d ON (d.project_slug,d.card_id,d.level)=(c.project_slug,c.id,c.review_level)
                AND d.status='applied' AND d.action<>'change'
            WHERE c.submitted_by IS NOT NULL AND c.proposed_type IS NOT NULL
              AND (c.blind_kind IS NULL OR c.status<>'draft') AND (%s::text IS NULL OR c.project_slug=%s)
              AND (c.submitted_by=%s OR hive_app.reviewer(c.approval_route))
              AND (%s::text IS NULL OR encode(sha256(convert_to(c.submitted_by, 'UTF8')), 'hex')=%s)
              AND (%s::text IS NOT NULL OR COALESCE(d.decided_at,c.created_at) >= %s::date::timestamp AT TIME ZONE 'UTC')
            ORDER BY c.created_at DESC, c.id""", (start, project, project, user.subject, person, person, person, start)).fetchall()
        groups: dict[str, dict] = {}
        for card in cards:
            key = card["submitted_by"]
            entry = groups.setdefault(key, {"key": contributor_key(key), "name": card["display_author"] or key,
                                            "projects": set(), "approved": 0, "declined": 0, "waiting": 0})
            entry["projects"].add(card["project_name"])
            if not card["in_period"]:
                continue
            if card["status"] in ("approved", "superseded", "retired") and card["decided_at"] is not None:
                entry["approved"] += 1
            elif card["status"] == "declined":
                entry["declined"] += 1
            elif card["status"] == "draft":
                entry["waiting"] += 1
        if person:
            return {"person": next(iter(groups.values())), "cards": cards} if cards else None
        return {"people": sorted(groups.values(), key=lambda row: (-row["approved"], row["name"].casefold(), row["key"]))}
