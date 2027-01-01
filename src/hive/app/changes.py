"""One reviewed change to many cards: filing it, and showing a reviewer what it does."""

from collections.abc import Sequence
from datetime import date
from pathlib import Path
from uuid import uuid4

import yaml
from psycopg import Connection
from psycopg.rows import DictRow
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hive.core.corpus import CLIENTS, CONCEPTS, UNREADABLE, client_card_type, split_card, within
from hive.serve.resolver import client_of_id
from hive.serve.retrieval import Corpus

from . import history
from .cards import ISO_DAY, MAX_CARD_CHARS, _header
from .corpus_checks import in_corpus
from .db import Identity, Store
from .review_checks import corpus_path

MAX_EDITS = 500
PAGE_CHARS = 40_000
_ENDED = ("superseded", "retired")


class Edit(BaseModel):
    """What one card should become: new content, an earlier version's content, or retired."""

    model_config = ConfigDict(extra="forbid")
    card_id: str = Field(min_length=1, max_length=512)
    content: str | None = None
    restore_version: int | None = None
    retire: bool = False

    @model_validator(mode="after")
    def one_action(self) -> "Edit":
        if sum((self.content is not None, self.restore_version is not None, self.retire)) != 1:
            raise ValueError("Give each card exactly one of content, restore_version or retire.")
        return self


def _check_id(card_id: str, project: str) -> None:
    corpus_path(card_id)  # Refuses ids that are not paths below the corpus folders.
    parts = card_id.split("/")
    # Search and the export skip index and log files, so a card by that name would never be seen.
    if parts[-1] in ("index", "log") or (parts[0] != "clients" and "db" in parts[:-1]):
        raise ValueError(f"{card_id}: database cards, index pages and logs are not reviewed cards.")
    if parts[0] == "clients" and (client_card_type(parts[1:]) is None or parts[1] != project):
        raise ValueError(f"{card_id}: a change for {project} may edit only its own memory "
                         f"and issue cards, and shared cards.")


def _check_content(card_id: str, content: str, project: str, current: str | None) -> None:
    def refuse(reason: str) -> None:
        raise ValueError(f"{card_id}: {reason}")

    if len(content) > MAX_CARD_CHARS or "\x00" in content:
        refuse(f"give a card of at most {MAX_CARD_CHARS} characters without NULs.")
    try:
        header, markdown = _header(content)
    except ValueError as error:
        refuse(str(error))
    if not markdown.strip():
        refuse("write the card's text below its header.")
    for field in ("title", "description"):
        if not isinstance(header.get(field), str) or not header[field].strip():
            refuse(f"give a {field} in the header.")
    if header.get("status") not in ("approved", *_ENDED):
        refuse("set status to approved, superseded or retired.")
    for field in ("since", "until"):
        value = header.get(field)
        if value not in (None, ""):
            try:
                if not isinstance(value, str) or not ISO_DAY.fullmatch(value):
                    raise ValueError
                date.fromisoformat(value)
            except ValueError:
                refuse(f"use a valid YYYY-MM-DD date in {field}.")
    if header["status"] in _ENDED and not header.get("until"):
        refuse("give the day it ended in until.")
    parts = card_id.split("/")
    if parts[0] == "clients":
        kind = client_card_type(parts[1:])
        if header.get("type", kind) != kind or header.get("client") != project:
            refuse(f"set client: {project} and type: {kind}, which its folder states.")
    else:
        kind = "correction" if "corrections" in parts[:-1] else "concept"
        if header.get("type") != kind:
            refuse(f"set type: {kind}. Corrections, and only they, live in a corrections folder.")
        if "client" in header:
            refuse("a shared card names no client.")
    if "submitted_by" in header:
        previous = split_card(current)[0].get("submitted_by") if current else None
        if header["submitted_by"] != previous:
            refuse("omit submitted_by; Hive records who submits a change.")


def _retired(card_id: str, content: str, today: date) -> str:
    try:
        header, markdown = split_card(content)
    except UNREADABLE:
        header = {}
    if not header:
        raise ValueError(f"{card_id}: its header cannot be read; give its new content instead.")
    if header.get("status") == "retired":
        raise ValueError(f"{card_id}: it is already retired.")
    header.update(status="retired", until=today.isoformat())
    return f"---\n{yaml.safe_dump(header, sort_keys=False, allow_unicode=True)}---\n{markdown}"


def file_change(store: Store, user: Identity, *, project: str, title: str, reason: str,
                edits: Sequence[Edit], corpus: Corpus | None, display_author: str | None = None,
                check_only: bool = False) -> str:
    """File one change for review and return its review card's id. Nothing is published.

    `check_only` refuses what filing would refuse and files nothing.
    """
    title = title.strip()
    if not title or not title.isprintable() or len(title) > 240:
        raise ValueError("title must be a non-empty line of at most 240 characters.")
    reason = reason.strip()
    if not reason or len(reason) > 6000 or "\x00" in reason:
        raise ValueError("Say why in at most 6000 characters.")
    if not 1 <= len(edits) <= MAX_EDITS:
        raise ValueError(f"A change edits from 1 to {MAX_EDITS} cards.")
    ids = [edit.card_id for edit in edits]
    if len(set(ids)) != len(ids):
        raise ValueError("Name each card once.")
    change_id = uuid4().hex
    with store.scope(user) as conn:
        store._require_project(conn, project)
        for card_id in ids:
            _check_id(card_id, project)
        current = history.latest(conn, ids)
        today = conn.execute("SELECT (now() AT TIME ZONE 'UTC')::date AS day").fetchall()[0]["day"]
        rows, listed = [], []
        for edit in edits:
            row = current.get(edit.card_id)
            before = row["content"] if row else None
            if edit.retire:
                if before is None:
                    raise ValueError(f"{edit.card_id}: {history.NOT_FOUND}")
                content, label = _retired(edit.card_id, before, today), "Retired"
            elif edit.restore_version is not None:
                try:
                    found = history.version(conn, edit.card_id, edit.restore_version)
                except ValueError as error:
                    raise ValueError(f"{edit.card_id}: {error}") from None
                if found["content"] is None:
                    raise ValueError(f"{edit.card_id}: that version records a deletion.")
                content, label = found["content"], f"Restored version {edit.restore_version}"
            else:
                content = edit.content or ""
                _check_content(edit.card_id, content, project, before)
                label = "Changed" if before is not None else "New card"
            if row is None and in_corpus(corpus, edit.card_id):
                raise ValueError(f"{edit.card_id}: the served corpus has this card but Hive has no "
                                 "version of it. Import the corpus's history first.")
            if before is not None and history.shown(content) == history.shown(before):
                raise ValueError(f"{edit.card_id}: this reads the same as the current version.")
            rows.append((project, change_id, edit.card_id, content, edit.restore_version,
                         row["version_id"] if row else None))
            listed.append(f"- {label}: {edit.card_id}")
        if check_only:
            return ""
        conn.execute(
            """INSERT INTO hive_app.cards
               (project_slug, id, title, body, proposed_type, summary, submitted_by, display_author,
                approval_route, submitter_email)
               VALUES (%s, %s, %s, %s, 'change', %s, %s, %s, %s, %s)""",
            (project, change_id, title, f"{reason}\n\n" + "\n".join(listed) + "\n", reason,
             user.subject, display_author or user.subject, store._approval_route(conn, project),
             user.verified_email))
        conn.execute("INSERT INTO hive_app.card_words VALUES (%s, %s, %s)", (project, change_id, reason))
        with conn.cursor() as cursor:
            cursor.executemany("""INSERT INTO hive_app.change_edits
                (project_slug, change_id, card_id, content, restored_version, base_id)
                VALUES (%s, %s, %s, %s, %s, %s)""", rows)
    return change_id


def differing(store: Store, user: Identity, project: str, folder: Path) -> list[Edit]:
    """The new and changed card files of a folder laid out as an export: the shared cards and
    `project`'s own. Another project's files are not read, since this user may not see their
    history. Missing files are left alone: retire a card by saying so."""
    if not folder.is_dir():
        raise ValueError(f"{folder} is not a folder.")
    found = {}
    for top, below in ((CONCEPTS, folder / CONCEPTS), (CLIENTS, folder / CLIENTS / project)):
        for path in sorted(below.rglob("*.md")):
            if path.is_symlink() or path.name in ("index.md", "log.md") or not within(path, folder.resolve()):
                continue
            name = path.relative_to(folder if top == CLIENTS else folder / top).with_suffix("")
            found[name.as_posix()] = path.read_text(encoding="utf-8")
    if not found:
        raise ValueError(f"{folder} holds no card files below {CONCEPTS}/ or {CLIENTS}/{project}/.")
    with store.scope(user) as conn:
        current = history.latest(conn, list(found))
    edits = [Edit(card_id=card_id, content=content) for card_id, content in found.items()
             if card_id not in current
             or history.shown(current[card_id]["content"]) != history.shown(content)]
    if not edits:
        raise ValueError("Every card in the folder reads the same as its current version.")
    return edits


def _added(edit: DictRow) -> str:
    lines = history.diff(edit["base"], edit["content"], "before", "after").splitlines()[2:]
    return "\n".join([edit["card_id"], *(line[1:] for line in lines if line.startswith("+"))])


def load(conn: Connection[DictRow], row: DictRow) -> None:
    """Attach a change card's edits to its row, for the checks and the reviewer."""
    row["edits"] = conn.execute(
        """SELECT e.card_id, e.content, e.restored_version, e.base_id, v.content AS base
             FROM hive_app.change_edits e
             LEFT JOIN hive_app.card_versions v ON v.version_id = e.base_id
            WHERE e.project_slug = %s AND e.change_id = %s ORDER BY e.card_id""",
        (row["project_slug"], row["id"])).fetchall()
    # What the change writes that was not there: the part a private data check reads.
    row["added"] = "\n".join(_added(edit) for edit in row["edits"])
    row["shared"] = any(client_of_id(edit["card_id"]) is None for edit in row["edits"])


def _status(content: str) -> object:
    try:
        return split_card(content)[0].get("status")
    except UNREADABLE:
        return None


def _action(edit: DictRow) -> str:
    if edit["restored_version"] is not None:
        return f"restored version {edit['restored_version']}"
    if edit["base"] is None:
        return "new card"
    if _status(edit["content"]) == "retired" != _status(edit["base"]):
        return "retired"
    return "changed"


def page(conn: Connection[DictRow], row: DictRow, offset: int) -> dict:
    """The differences of a loaded change, whole ones only, from `offset` on."""
    edits = row["edits"]
    if not 0 <= offset < len(edits):
        raise ValueError(f"offset must be from 0 to {len(edits) - 1}.")
    listed: list[dict] = []
    size = 0
    for edit in edits[offset:]:
        difference = history.diff(edit["base"], edit["content"], edit["card_id"], edit["card_id"])
        if listed and size + len(difference) > PAGE_CHARS:
            break
        size += len(difference)
        listed.append({"card_id": edit["card_id"], "change": _action(edit), "diff": difference})
    current = history.latest(conn, [edit["card_id"] for edit in edits])
    end = offset + len(listed)
    return {"cards": len(edits), "offset": offset, "next_offset": end if end < len(edits) else None,
            # Publishing refuses these: someone else changed them after this change was filed.
            "changed_since_filing": [edit["card_id"] for edit in edits
                                     if (current.get(edit["card_id"]) or {}).get("version_id")
                                     != edit["base_id"]],
            "edits": listed}
