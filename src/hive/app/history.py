"""The published versions of every card: what each one said, who changed it, who approved it, when."""

import re
from collections.abc import Sequence
from datetime import UTC, datetime, time, timedelta
from difflib import unified_diff
from typing import Any

import yaml
from psycopg import Connection, Cursor
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb

from hive.core.corpus import split_card
from hive.serve.resolver import client_of_id

from .db import Identity, Store
from .review_checks import render_card

# One lock for every writer of the queue and the history (see ReviewWorker).
LOCK = 626154229
NOT_FOUND = "No such card or version in your projects."
_SUBMITTER = re.compile(r"^submitted_by:.*\n(?:[ \t].*\n)*", re.MULTILINE)
_LATEST = """SELECT DISTINCT ON (card_id) version_id, card_id, client, content FROM hive_app.card_versions
             {where} ORDER BY card_id, published_at DESC, version_id DESC"""


def writing(conn: Connection[Any]) -> None:
    """Let this transaction read every card and add versions, one writer at a time."""
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
    conn.execute("SELECT set_config('hive_app.review_worker','yes',true), "
                 "set_config('hive_app.review_write','yes',true)")


def record(conn: Connection[Any], card_id: str, content: str | None, *, changed_by: str, source: str,
           origin: str, approvals: Sequence[dict] = (), summary: str = "",
           published_at: datetime | None = None) -> bool:
    """Add one version. False when this origin already recorded the card."""
    return conn.execute(
        """INSERT INTO hive_app.card_versions
             (card_id, client, content, changed_by, approvals, published_at, source, origin, summary)
           VALUES (%s, %s, %s, %s, %s, COALESCE(%s, clock_timestamp()), %s, %s, %s)
           ON CONFLICT (card_id, origin) DO NOTHING""",
        (card_id, client_of_id(card_id), content, changed_by, Jsonb(list(approvals)),
         published_at, source, origin, summary)).rowcount == 1


def approvals(conn: Connection[DictRow] | Cursor[DictRow], project: str, row_id: str) -> list[dict]:
    rows = conn.execute("""SELECT level, display_name, decided_at FROM hive_app.approval_decisions
            WHERE project_slug=%s AND card_id=%s AND status='applied' AND action<>'decline'
            ORDER BY level, decided_at""", (project, row_id)).fetchall()
    return [{"level": row["level"], "name": row["display_name"],
             "decided_at": row["decided_at"].astimezone(UTC).isoformat()} for row in rows]


def latest(conn: Connection[DictRow], card_ids: Sequence[str] | None = None) -> dict[str, DictRow]:
    """The current version of each card, or of each one named. Deleted cards have no content."""
    if card_ids is None:
        rows = conn.execute(_LATEST.format(where="")).fetchall()
    else:
        rows = conn.execute(_LATEST.format(where="WHERE card_id = ANY(%s)"), (list(card_ids),)).fetchall()
    return {row["card_id"]: row for row in rows}


def shown(content: str | None) -> str:
    """A card file without the header line that holds the submitter's sign-in subject."""
    text = content or ""
    end = text.find("\n---", 3) + 1
    if not text.startswith("---") or not end:
        return text
    return _SUBMITTER.sub("", text[:end]) + text[end:]


def diff(old: str | None, new: str | None, old_label: str, new_label: str) -> str:
    lines = unified_diff(shown(old).splitlines(), shown(new).splitlines(), old_label, new_label, lineterm="")
    return "\n".join(lines)


def _versions(conn: Connection[DictRow], card_id: str) -> list[DictRow]:
    """Newest first. RLS leaves a client card's rows out for anyone outside its project.

    A version is numbered by its place in time, not by when Hive recorded it: an import can add
    history that is older than what Hive already holds.
    """
    rows = conn.execute("""SELECT row_number() OVER (ORDER BY published_at, version_id) AS number,
                   content, changed_by, approvals, published_at, source, summary
            FROM hive_app.card_versions WHERE card_id=%s ORDER BY number DESC""", (card_id,)).fetchall()
    if not rows:
        raise ValueError(NOT_FOUND)
    return rows


def version(conn: Connection[DictRow], card_id: str, number: int) -> DictRow:
    found = next((row for row in _versions(conn, card_id) if row["number"] == number), None)
    if found is None:
        raise ValueError(NOT_FOUND)
    return found


def recorded(conn: Connection[DictRow], card_id: str) -> bool:
    return conn.execute("SELECT 1 FROM hive_app.card_versions WHERE card_id=%s LIMIT 1",
                        (card_id,)).fetchone() is not None


def _title(content: str | None) -> str | None:
    try:
        title = split_card(content or "")[0].get("title")
    except yaml.YAMLError:
        return None
    return title if isinstance(title, str) else None


def versions(store: Store, user: Identity, card_id: str) -> list[dict]:
    with store.scope(user) as conn:
        rows = _versions(conn, card_id)
    return [{"version": row["number"], "published_at": row["published_at"],
             "title": _title(row["content"]),
             "changed_by": row["changed_by"], "approvals": row["approvals"], "source": row["source"],
             "summary": row["summary"], "deleted": row["content"] is None, "current": index == 0}
            for index, row in enumerate(rows)]


def content(store: Store, user: Identity, card_id: str, number: int) -> str:
    with store.scope(user) as conn:
        return shown(version(conn, card_id, number)["content"])


def compare(store: Store, user: Identity, card_id: str, old: int, new: int) -> str:
    """The lines that changed from version `old` to version `new`; empty when they read the same."""
    with store.scope(user) as conn:
        found = {row["number"]: row["content"] for row in _versions(conn, card_id)}
    if old not in found or new not in found:
        raise ValueError(NOT_FOUND)
    return diff(found[old], found[new], f"version {old}", f"version {new}")


def backfill(conn: Connection[Any]) -> None:
    """Give cards that were published before versions existed the versions Hive can still tell."""
    writing(conn)
    with conn.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute("""SELECT c.* FROM hive_app.cards c
            WHERE c.published_id IS NOT NULL AND c.status IN ('approved', 'superseded', 'retired')
              AND NOT c.publication_pending
              AND NOT EXISTS (SELECT 1 FROM hive_app.card_versions v WHERE v.card_id = c.published_id)
            ORDER BY c.created_at, c.id""").fetchall()
        for row in rows:
            decision = cursor.execute("""SELECT decision_id, take_effect_at FROM hive_app.approval_decisions
                WHERE project_slug=%s AND card_id=%s AND status='applied' ORDER BY level DESC LIMIT 1""",
                                      (row["project_slug"], row["id"])).fetchone()
            at = decision["take_effect_at"] if decision and decision["take_effect_at"] else row["created_at"]
            trail = approvals(cursor, row["project_slug"], row["id"])
            details: dict = {"changed_by": row["display_author"] or row["submitted_by"] or "Unknown",
                             "source": "review", "summary": row["title"]}
            record(conn, row["published_id"], row["body"], approvals=trail, published_at=at,
                   origin=f"{decision['decision_id']}-{row['id']}" if decision else f"backfill-{row['id']}",
                   **details)
            if row["status"] == "approved":
                continue
            try:
                ended = render_card(row, status=row["status"])
            except ValueError:
                continue
            until = datetime.combine(row["until"], time(), UTC) if row["until"] else at
            # Strictly later: an import puts Git's form of the published card at that card's time,
            # which must stay before its end.
            record(conn, row["published_id"], ended,
                   published_at=max(at + timedelta(microseconds=1), until),
                   origin=f"ended-{row['id']}", **details)
