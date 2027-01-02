"""Training courses in Hive App: filing one for review, showing it, and its published versions."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from uuid import uuid4

from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from hive.learn.course import (
    COURSES,
    Cards,
    Course,
    check,
    is_slug,
    parse,
    stamp,
)
from hive.serve.resolver import card_files, client_of_id
from hive.serve.retrieval import Corpus

from . import history
from .db import Identity, Store

PAGE_CHARS = 40_000
NOT_FOUND = "There is no such course or version."
CHANGED_CARD = "A card this course quotes changed after it was filed. File the course again."
OVERTAKEN = "The course got a new version after this one was filed. File it again."
_SHOWN_ERRORS = 20
_LATEST = """SELECT DISTINCT ON (course_id) version_id, course_id, files, published_at
             FROM hive_app.course_versions {where}
             ORDER BY course_id, published_at DESC, version_id DESC"""


def shared_cards(conn: Connection[DictRow], corpus: Corpus | None) -> Cards:
    """Every shared card as Hive has it now. `conn` must be able to read shared card versions."""
    return overlay(corpus, {card_id: row["content"]
                            for card_id, row in history.latest(conn).items()})


def overlay(corpus: Corpus | None, versions: Mapping[str, str | None]) -> Cards:
    """Each shared card's latest version, None for a deleted one, or the served file of a card
    Hive has no version of."""
    texts: dict[str, str] = {}
    unreadable: set[str] = set()
    if corpus is not None:
        for found in card_files(corpus.concepts_dir):
            try:
                texts[found.id] = found.path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                unreadable.add(found.id)
    for card_id, content in versions.items():
        if client_of_id(card_id) is None:
            unreadable.discard(card_id)
            if content is None:
                texts.pop(card_id, None)
            else:
                texts[card_id] = content
    cards = Cards(texts)
    cards.unreadable.update(unreadable)
    return cards


def latest(conn: Connection[DictRow], course_id: str) -> DictRow | None:
    return conn.execute(_LATEST.format(where="WHERE course_id = %s"), (course_id,)).fetchone()


def record(conn: Connection[DictRow], course_id: str, files: Mapping[str, str] | None, *,
           changed_by: str, source: str, origin: str, approvals: Sequence[dict] = (),
           summary: str = "", published_at: datetime | None = None) -> bool:
    """Add one version. False when this origin already recorded the course."""
    return conn.execute(
        """INSERT INTO hive_app.course_versions
             (course_id, files, changed_by, approvals, published_at, source, origin, summary)
           VALUES (%s, %s, %s, %s, COALESCE(%s, clock_timestamp()), %s, %s, %s)
           ON CONFLICT (course_id, origin) DO NOTHING""",
        (course_id, None if files is None else Jsonb(dict(files)), changed_by,
         Jsonb(list(approvals)), published_at, source, origin, summary)).rowcount == 1


def current_versions(conn: Connection[DictRow]) -> list[DictRow]:
    """The latest version of every course that is still published."""
    return [row for row in conn.execute(_LATEST.format(where="")).fetchall() if row["files"] is not None]


def new_titles(conn: Connection[DictRow], rows: Sequence[DictRow]) -> list[str]:
    """The titles of the courses these waiting review rows would publish for the first time, one for
    each course: a course filed twice has two rows."""
    if not rows:
        return []
    # A course's latest version with no files records its deletion, so it counts as new again.
    new = {(draft["project_slug"], draft["draft_id"]): draft["course_id"] for draft in conn.execute(
        """SELECT d.project_slug, d.draft_id, d.course_id FROM hive_app.course_drafts d
            WHERE (d.project_slug, d.draft_id) IN (SELECT * FROM unnest(%s::text[], %s::text[]))
              AND NOT COALESCE((SELECT v.files IS NOT NULL FROM hive_app.course_versions v
                                 WHERE v.course_id = d.course_id
                                 ORDER BY v.published_at DESC, v.version_id DESC LIMIT 1), false)""",
        ([row["project_slug"] for row in rows], [row["id"] for row in rows]))}
    titles = {new[key]: row["title"] for row in rows
              if (key := (row["project_slug"], row["id"])) in new}
    return list(titles.values())


def export_files(conn: Connection[DictRow]) -> dict[str, str]:
    """The current files of every published course, by corpus path."""
    return {f"{COURSES}/{row['course_id']}/{name}": text
            for row in current_versions(conn)
            for name, text in row["files"].items()}


def course_id_of(product: str, slug: str) -> str:
    if not is_slug(product) or not is_slug(slug) or product == "clients":
        raise ValueError("Name the course by a product slug and a course slug: lowercase letters, "
                         "digits and single hyphens.")
    return f"{product}/{slug}"


def _refuse(errors: list[str]) -> None:
    more = len(errors) - _SHOWN_ERRORS
    raise ValueError("\n".join(errors[:_SHOWN_ERRORS])
                     + (f"\nand {more} more" if more > 0 else ""))


def _parsed(files: Mapping[str, str]) -> Course:
    course, errors = parse(files)
    if course is None:
        _refuse(errors)
    assert course is not None
    return course


def file_course(store: Store, user: Identity, *, project: str, product: str, course: str,
                files: Mapping[str, str], reason: str, corpus: Corpus | None,
                display_author: str | None = None, check_only: bool = False) -> str:
    """File a whole course, new or updated, for review and return its review card's id.

    Hive writes the fingerprints, so a draft needs none. `check_only` refuses what filing would
    refuse and files nothing.
    """
    course_id = course_id_of(product, course)
    reason = reason.strip()
    if not reason or len(reason) > 6000 or "\x00" in reason:
        raise ValueError("Say why in at most 6000 characters.")
    parsed = _parsed(files)
    draft_id = uuid4().hex
    with store.scope(user) as conn:
        store._require_project(conn, project)
        report = check(parsed, shared_cards(conn, corpus), stamped=False)
        if report.errors:
            _refuse(report.errors)
        stamped, errors = stamp(files, report.fingerprints)
        if errors:
            _refuse(errors)
        current = latest(conn, course_id)
        base = current["files"] if current else None
        if base == stamped:
            raise ValueError("The course reads the same as its current version.")
        if check_only:
            return ""
        listed = [f"- {_action(base or {}, stamped, name).capitalize()}: {name}"
                  for name in _changed(base or {}, stamped)]
        title = parsed.manifest.title
        body = (f"{reason}\n\n{'Update of' if base else 'New'} course {COURSES}/{course_id}/\n"
                + "\n".join(listed) + "\n")
        conn.execute(
            """INSERT INTO hive_app.cards
               (project_slug, id, title, body, proposed_type, summary, submitted_by, display_author,
                approval_route, submitter_email)
               VALUES (%s, %s, %s, %s, 'course', %s, %s, %s, %s, %s)""",
            (project, draft_id, title, body, reason, user.subject, display_author or user.subject,
             store._approval_route(conn, project), user.verified_email))
        conn.execute("INSERT INTO hive_app.card_words VALUES (%s, %s, %s)", (project, draft_id, reason))
        conn.execute("""INSERT INTO hive_app.course_drafts
                        (project_slug, draft_id, course_id, files, base_id)
                        VALUES (%s, %s, %s, %s, %s)""",
                     (project, draft_id, course_id, Jsonb(stamped),
                      current["version_id"] if current else None))
    return draft_id


def _changed(base: Mapping[str, str], files: Mapping[str, str]) -> list[str]:
    return sorted(name for name in base.keys() | files.keys() if base.get(name) != files.get(name))


def _action(base: Mapping[str, str], files: Mapping[str, str], name: str) -> str:
    return "new file" if name not in base else "removed" if name not in files else "changed"


def load(conn: Connection[DictRow], row: DictRow) -> None:
    """Attach a course draft to its review row, for the checks and the reviewer."""
    draft = conn.execute(
        """SELECT d.course_id, d.files, d.base_id, v.files AS base
             FROM hive_app.course_drafts d
             LEFT JOIN hive_app.course_versions v ON v.version_id = d.base_id
            WHERE d.project_slug = %s AND d.draft_id = %s""",
        (row["project_slug"], row["id"])).fetchall()[0]
    draft["base"] = draft["base"] or {}
    row["course"] = draft
    # What the draft writes that was not there: the part a private data check reads.
    row["added"] = "\n".join(
        line[1:] for name in _changed(draft["base"], draft["files"])
        for line in history.diff(draft["base"].get(name), draft["files"].get(name),
                                 "before", "after").splitlines()[2:]
        if line.startswith("+"))
    # A course is read by every project, as a shared card is.
    row["shared"] = True


def problem(draft: DictRow, cards: Cards) -> str | None:
    """Why the draft can no longer be published as it was reviewed, or None."""
    course, errors = parse(draft["files"])
    if course is None:
        return CHANGED_CARD
    report = check(course, cards)
    return CHANGED_CARD if errors or report.errors or report.stale else None


def publication(draft: DictRow) -> tuple[dict[str, str | None], dict[str, str | None]]:
    """The files that publishing writes, None for one it removes, and what each should hold now."""
    folder = f"{COURSES}/{draft['course_id']}"
    names = _changed(draft["base"], draft["files"])
    return ({f"{folder}/{name}": draft["files"].get(name) for name in names},
            {f"{folder}/{name}": draft["base"].get(name) for name in names})


def page(conn: Connection[DictRow], row: DictRow, offset: int) -> dict:
    """The differences of a loaded draft from the version it was filed against, whole files only."""
    draft = row["course"]
    base, files = draft["base"], draft["files"]
    names = _changed(base, files)
    if not 0 <= offset < len(names):
        raise ValueError(f"offset must be from 0 to {len(names) - 1}.")
    listed: list[dict] = []
    size = 0
    for name in names[offset:]:
        difference = history.diff(base.get(name), files.get(name), name, name)
        if listed and size + len(difference) > PAGE_CHARS:
            break
        size += len(difference)
        listed.append({"file": name, "change": _action(base, files, name), "diff": difference})
    current = latest(conn, draft["course_id"])
    end = offset + len(listed)
    return {"course": draft["course_id"], "new": draft["base_id"] is None, "files": len(names),
            "offset": offset, "next_offset": end if end < len(names) else None, "edits": listed,
            "source_cards": _parsed(files).cited(),
            # Publishing refuses this, and a card that `changed_cards` names.
            "newer_version_since_filing":
                (current["version_id"] if current else None) != draft["base_id"]}


def changed_cards(draft: DictRow, cards: Cards) -> dict[str, str]:
    """The cards a loaded draft quotes that changed or ended since it was filed, with why."""
    return check(_parsed(draft["files"]), cards).stale


def status(parsed: tuple[Course | None, list[str]], cards: Cards) -> dict:
    """What of a published course, as `parse` read it, is held back now. A course with `problems`
    cannot be shown."""
    course, errors = parsed
    if course is None:
        return {"problems": errors, "changed_cards": {}, "paused_questions": [],
                "updating_lessons": []}
    report = check(course, cards)
    # A card already listed as changed needs no second entry saying it is no longer a source.
    errors = [error for error in report.errors
              if not any(error.startswith(f"card {card_id}:") for card_id in report.stale)]
    return {"problems": errors, "changed_cards": report.stale, "paused_questions": report.paused,
            "updating_lessons": report.updating}


def _summary(course_id: str, files: Mapping[str, str], cards: Cards) -> dict:
    course, errors = parse(files)
    held = status((course, errors), cards)
    return {"course": course_id, "title": course.manifest.title if course else None,
            "lessons": len(course.lessons) if course else 0,
            "questions": sum(1 for _ in course.questions()) if course else 0, **held}


def published(store: Store, user: Identity, corpus: Corpus | None) -> list[dict]:
    """Every published course with what is paused in it now, by course id."""
    with store.scope(user) as conn:
        cards = shared_cards(conn, corpus)
        rows = current_versions(conn)
    return [{**_summary(row["course_id"], row["files"], cards),
             "published_at": row["published_at"]}
            for row in rows]


def read(store: Store, user: Identity, course_id: str, corpus: Corpus | None,
         version: int | None = None) -> dict:
    """One course: its versions, the files of one (the current unless named) and what is paused."""
    with store.scope(user) as conn:
        rows = conn.execute(
            """SELECT row_number() OVER (ORDER BY published_at, version_id) AS number, files,
                      changed_by, approvals, published_at, source, summary
                 FROM hive_app.course_versions WHERE course_id = %s ORDER BY number DESC""",
            (course_id,)).fetchall()
        cards = shared_cards(conn, corpus)
    found = next((row for row in rows if version in (None, row["number"])), None)
    if found is None:
        raise ValueError(NOT_FOUND)
    files = found["files"]
    return {"course": course_id, "version": found["number"], "current": found is rows[0],
            "versions": [{"version": row["number"], "published_at": row["published_at"],
                          "changed_by": row["changed_by"], "approvals": row["approvals"],
                          "source": row["source"], "summary": row["summary"],
                          "deleted": row["files"] is None} for row in rows],
            "files": files, **(status(parse(files), cards) if files is not None else {})}
