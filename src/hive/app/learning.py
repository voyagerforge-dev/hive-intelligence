"""Each learner's private progress in the published courses, scheduled with FSRS.

The web pages and the connector tools share this module, so a person has one learning record.
Every function takes a connection inside `Store.scope`, where Postgres limits each row to the
signed-in subject. A question that quotes a changed card is paused: it is never offered or due.
"""

import json
import random
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from secrets import token_hex
from typing import Any, Literal

from fsrs import Card, Rating, Scheduler, State
from psycopg import Connection
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from hive.learn.course import Course, Lesson, Question, parse
from hive.serve.retrieval import Corpus

from . import courses

NOT_FOUND = "There is no such course."
NO_QUESTION = "That question is not in the course, or is paused while a card it quotes is updated."
NO_LESSON = "That lesson is not in the course."
ROUND_SIZE = 6
# A wrong second try shows the answer.
WRONG_TRIES = 2
Outcome = Literal["first_try", "with_help", "missed"]
_RATINGS = {"first_try": Rating.Good, "with_help": Rating.Hard, "missed": Rating.Again}
_TABLES = ("learning_marks", "learning_lessons", "learning_tours", "learning_rounds",
           "learning_flags")


@dataclass(frozen=True)
class Published:
    """A published course as a learner can use it now."""

    course_id: str
    course: Course
    paused: frozenset[str]      # question ids
    updating: frozenset[str]    # lesson slugs
    changed: frozenset[str]     # card ids
    card_titles: Mapping[str, str]

    @property
    def title(self) -> str:
        return self.course.manifest.title

    def live(self, lessons: Iterable[str] | None = None) -> list[tuple[str, Question]]:
        """The questions that can be asked now, each with its lesson, in course order."""
        wanted = None if lessons is None else set(lessons)
        return [(slug, question) for slug, question in self.course.questions()
                if question.id not in self.paused and (wanted is None or slug in wanted)]

    def question(self, question_id: str) -> tuple[str, Question]:
        for slug, question in self.live():
            if question.id == question_id:
                return slug, question
        raise ValueError(NO_QUESTION)

    def lesson(self, slug: str) -> Lesson:
        if slug not in self.course.lessons:
            raise ValueError(NO_LESSON)
        return self.course.lessons[slug]


@dataclass(frozen=True)
class Catalogue:
    courses: dict[str, Published]
    held: list[str]     # titles of published courses that cannot be shown now


def catalogue(conn: Connection[DictRow], corpus: Corpus | None,
              only: set[str] | None = None) -> Catalogue:
    """The published courses as learners can use them now, all of them or those `only` names."""
    rows = [row for row in courses.current_versions(conn)
            if only is None or row["course_id"] in only]
    found: dict[str, Published] = {}
    held: list[str] = []
    if not rows:
        return Catalogue(found, held)
    cards = courses.shared_cards(conn, corpus)
    titles = {card_id: str(card.header.get("title") or "Card") for card_id, card in cards.cards.items()}
    for row in rows:
        course, errors = parse(row["files"])
        status = courses.status((course, errors), cards)
        if course is None or status["problems"]:
            held.append(course.manifest.title if course else row["course_id"])
            continue
        found[row["course_id"]] = Published(
            row["course_id"], course, frozenset(status["paused_questions"]),
            frozenset(status["updating_lessons"]), frozenset(status["changed_cards"]), titles)
    return Catalogue(found, held)


def published(conn: Connection[DictRow], corpus: Corpus | None, course_id: str) -> Published:
    found = catalogue(conn, corpus).courses.get(course_id)
    if found is None:
        raise ValueError(NOT_FOUND)
    return found


def _hash(*parts: Any) -> str:
    return sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()[:16]


def question_hash(question: Question) -> str:
    return _hash(question.kind, question.prompt, question.answer, question.wrong, question.accept)


def lesson_hash(lesson: Lesson) -> str:
    return _hash(lesson.model_dump(mode="json"))


def _item_hash(found: Published, kind: str, item_id: str) -> str | None:
    if kind == "lesson":
        lesson = found.course.lessons.get(item_id)
        return lesson_hash(lesson) if lesson else None
    return next((question_hash(question) for _, question in found.course.questions()
                 if question.id == item_id), None)


@dataclass(frozen=True)
class Progress:
    marks: dict[str, DictRow]   # by question id, only for questions that still read the same
    lessons: set[str]
    visited: set[str]           # tour stop titles
    current_stop: str | None
    flags: set[tuple[str, str]]


def progress(conn: Connection[DictRow], found: Published) -> Progress:
    hashes = {question.id: question_hash(question) for _, question in found.course.questions()}
    marks = {row["question_id"]: row for row in conn.execute(
        "SELECT * FROM hive_app.learning_marks WHERE course_id = %s", (found.course_id,))
        if hashes.get(row["question_id"]) == row["item_hash"]}
    lessons = {row["lesson"] for row in conn.execute(
        "SELECT lesson FROM hive_app.learning_lessons WHERE course_id = %s", (found.course_id,))}
    tour = conn.execute("SELECT visited, current_stop FROM hive_app.learning_tours WHERE course_id = %s",
                        (found.course_id,)).fetchone()
    # The subject is named because a second policy lets the flag count read every row.
    flags = {(row["kind"], row["item_id"]) for row in conn.execute(
        """SELECT kind, item_id, item_hash FROM hive_app.learning_flags
            WHERE course_id = %s AND subject = current_setting('hive_app.subject')""",
        (found.course_id,)) if _item_hash(found, row["kind"], row["item_id"]) == row["item_hash"]}
    titles = {stop.title for stop in found.course.manifest.tour}
    return Progress(marks, lessons & set(found.course.lessons),
                    set(tour["visited"]) & titles if tour else set(),
                    tour["current_stop"] if tour else None, flags)


@dataclass(frozen=True)
class Standing:
    stops: int
    visited: int
    lessons: int
    read: int
    questions: int      # live ones
    practiced: int
    right: int          # latest answer right at once
    mastered: int       # recalled again after first learning it
    due: int

    @property
    def percent(self) -> int:
        total = self.stops + self.lessons + self.questions
        return round(100 * (self.visited + self.read + self.right) / total) if total else 0


def mastered(mark: Mapping[str, Any]) -> bool:
    return Card.from_dict(mark["card"]).state == State.Review


def standing(found: Published, own: Progress, now: datetime,
             lessons: Iterable[str] | None = None) -> Standing:
    """Counts over the whole course, or over the named lessons (without tour stops)."""
    wanted = list(found.course.lessons if lessons is None else lessons)
    ids = [question.id for _, question in found.live(wanted)]
    marks = [own.marks[each] for each in ids if each in own.marks]
    return Standing(
        len(found.course.manifest.tour) if lessons is None else 0,
        len(own.visited) if lessons is None else 0,
        len(wanted), len(own.lessons & set(wanted)), len(ids), len(marks),
        sum(mark["first_try"] for mark in marks), sum(mastered(mark) for mark in marks),
        sum(mark["due"] <= now for mark in marks))


def resume_stop(found: Published, own: Progress) -> int:
    """The order of the stop to open: where the learner was, else the first not yet visited."""
    tour = found.course.manifest.tour
    if len(own.visited) < len(tour):
        for stop in tour:
            if stop.title == own.current_stop:
                return stop.order
        return next(stop.order for stop in tour if stop.title not in own.visited)
    return 1


def summary(conn: Connection[DictRow], found: Published, now: datetime, detail: bool = False) -> dict:
    """The learner's standing in one course, as the connector gives it."""
    own = progress(conn, found)
    total = standing(found, own, now)
    next_lesson = next((slug for slug in found.course.lessons if slug not in own.lessons), None)
    stop = resume_stop(found, own)
    out: dict[str, Any] = {
        "course": found.course_id, "title": found.title,
        "tour": {"stops": total.stops, "visited": total.visited, "resume_at": stop,
                 "resume_title": found.course.manifest.tour[stop - 1].title},
        "lessons": {"total": total.lessons, "read": total.read, "next": next_lesson},
        "questions": {"available": total.questions, "paused": len(found.paused),
                      "practiced": total.practiced, "right_first_time": total.right,
                      "mastered": total.mastered, "due": total.due},
        "updating_lessons": sorted(found.updating),
    }
    if detail:
        out["modules"] = []
        for module in found.course.manifest.modules:
            part = standing(found, own, now, module.lessons)
            out["modules"].append({
                "id": module.id, "title": module.title, "available": part.questions,
                "mastered": part.mastered, "due": part.due,
                "lessons": [{"lesson": slug, "title": found.course.lessons[slug].title,
                             "read": slug in own.lessons} for slug in module.lessons]})
        out["tour"]["titles"] = [stop.title for stop in found.course.manifest.tour]
    return out


def practice_items(conn: Connection[DictRow], found: Published, focus: str, now: datetime) -> dict:
    own = progress(conn, found)
    items = []
    for question_id in queue(found, own.marks, focus, now):
        slug, question = found.question(question_id)
        mark = own.marks.get(question_id)
        item = {"question": question.id, "lesson": slug,
                "lesson_title": found.course.lessons[slug].title, "kind": question.kind,
                "prompt": question.prompt,
                "state": "new" if mark is None else "due" if mark["due"] <= now else "later",
                "answer": question.answer, "hints": question.hints,
                "sources": sources(found, question)}
        if question.kind == "choice":
            item["choices"] = [text for _, text in options(question, token_hex(8))]
        if question.accept:
            item["also_accepted"] = question.accept
        items.append(item)
    return {"course": found.course_id, "focus": focus, "questions": items,
            "paused": len(found.paused)}


def focus_lessons(found: Published, focus: str) -> list[str] | None:
    """The lessons a practice focus names; None for the due queue across the course."""
    if focus == "due":
        return None
    kind, _, name = focus.partition(":")
    if kind == "module":
        for module in found.course.manifest.modules:
            if module.id == name:
                return module.lessons
    if kind == "lesson" and name in found.course.lessons:
        return [name]
    raise ValueError("Practice the due questions, a module or a lesson.")


def queue(found: Published, marks: Mapping[str, DictRow], focus: str, now: datetime) -> list[str]:
    """Question ids to ask: due ones first, longest due first, then new ones in course order.

    A named module or lesson then adds the rest, the soonest due first.
    """
    ids = [question.id for _, question in found.live(focus_lessons(found, focus))]
    seen = sorted((each for each in ids if each in marks), key=lambda each: marks[each]["due"])
    due = [each for each in seen if marks[each]["due"] <= now]
    new = [each for each in ids if each not in marks]
    if focus == "due":
        return (due + new)[:ROUND_SIZE]
    return due + new + [each for each in seen if marks[each]["due"] > now]


def record_mark(conn: Connection[DictRow], found: Published, question_id: str, outcome: Outcome,
                now: datetime) -> tuple[datetime, bool]:
    """Schedule the next review of a question and return when it is due and whether it is mastered."""
    if outcome not in _RATINGS:
        raise ValueError("result is first_try, with_help or missed.")
    _, question = found.question(question_id)
    item = question_hash(question)
    row = conn.execute("""SELECT card, item_hash FROM hive_app.learning_marks
                           WHERE course_id = %s AND question_id = %s FOR UPDATE""",
                       (found.course_id, question_id)).fetchone()
    card = Card.from_dict(row["card"]) if row and row["item_hash"] == item else Card()
    card, _ = Scheduler().review_card(card, _RATINGS[outcome], review_datetime=now)
    conn.execute(
        """INSERT INTO hive_app.learning_marks
             (subject, course_id, question_id, item_hash, card, due, first_try, answered_at)
           VALUES (current_setting('hive_app.subject'), %s, %s, %s, %s, %s, %s, %s)
           ON CONFLICT (subject, course_id, question_id) DO UPDATE SET
             item_hash = EXCLUDED.item_hash, card = EXCLUDED.card, due = EXCLUDED.due,
             first_try = EXCLUDED.first_try, answered_at = EXCLUDED.answered_at""",
        (found.course_id, question_id, item, Jsonb(card.to_dict()), card.due, outcome == "first_try",
         now))
    return card.due, card.state == State.Review


def set_lesson(conn: Connection[DictRow], found: Published, slug: str, done: bool) -> None:
    found.lesson(slug)
    if done:
        conn.execute("""INSERT INTO hive_app.learning_lessons (subject, course_id, lesson)
                        VALUES (current_setting('hive_app.subject'), %s, %s) ON CONFLICT DO NOTHING""",
                     (found.course_id, slug))
    else:
        conn.execute("DELETE FROM hive_app.learning_lessons WHERE course_id = %s AND lesson = %s",
                     (found.course_id, slug))


def visit(conn: Connection[DictRow], found: Published, order: int) -> None:
    """Mark a tour stop visited and make it the one to resume at."""
    title = next((stop.title for stop in found.course.manifest.tour if stop.order == order), None)
    if title is None:
        raise ValueError("That stop is not on the tour.")
    conn.execute(
        """INSERT INTO hive_app.learning_tours (subject, course_id, visited, current_stop)
           VALUES (current_setting('hive_app.subject'), %s, %s, %s)
           ON CONFLICT (subject, course_id) DO UPDATE SET current_stop = EXCLUDED.current_stop,
             visited = CASE WHEN hive_app.learning_tours.visited @> EXCLUDED.visited
                            THEN hive_app.learning_tours.visited
                            ELSE hive_app.learning_tours.visited || EXCLUDED.visited END""",
        (found.course_id, Jsonb([title]), title))


def set_flag(conn: Connection[DictRow], found: Published, kind: str, item_id: str, on: bool) -> None:
    if kind not in ("lesson", "question"):
        raise ValueError("Flag a lesson or a question.")
    item = _item_hash(found, kind, item_id)
    if item is None:
        raise ValueError(NO_LESSON if kind == "lesson" else NO_QUESTION)
    conn.execute("""DELETE FROM hive_app.learning_flags WHERE course_id = %s AND kind = %s
                     AND item_id = %s AND subject = current_setting('hive_app.subject')""",
                 (found.course_id, kind, item_id))
    if on:
        conn.execute("""INSERT INTO hive_app.learning_flags (subject, course_id, kind, item_id, item_hash)
                        VALUES (current_setting('hive_app.subject'), %s, %s, %s, %s)""",
                     (found.course_id, kind, item_id, item))


def option_id(text: str) -> str:
    # Names a choice without telling the page which one is right.
    return _hash(text)


def options(question: Question, seed: str) -> list[tuple[str, str]]:
    """The choices of a choice question as (id, text), in an order fixed by the seed."""
    texts = [question.answer, *question.wrong]
    random.Random(f"{seed}/{question.id}").shuffle(texts)
    return [(option_id(text), text) for text in texts]


def _plain(text: str) -> str:
    return " ".join(text.casefold().split()).strip("`\"' ").rstrip(".").strip()


@dataclass(frozen=True)
class Attempt:
    tried: list[str]            # ids of wrong choices, or one mark per wrong typed value
    outcome: Outcome | None     # None while the learner may try again
    message: str


def attempt(question: Question, tried: list[str], hints: int, *, choice: str | None = None,
            typed: str | None = None, had_it: bool | None = None, scored: bool = True) -> Attempt:
    """Grade one try. A typed value is compared here and never stored.

    A tour check is not `scored`: it records nothing and offers no hints, so its messages
    promise neither.
    """
    if question.kind == "explain":
        if had_it is None:
            return Attempt(tried, None, "")
        if not had_it:
            return Attempt(tried, "missed", "This question will return soon." if scored
                           else "The model answer is shown below.")
        message = "Marked as right." if not hints else "Marked as right with a hint."
        return Attempt(tried, "first_try" if not hints else "with_help",
                       message if scored else "You had it.")
    if question.kind == "choice":
        if choice not in {option_id(text) for text in [question.answer, *question.wrong]} \
                or choice in tried:
            return Attempt(tried, None, "Pick an answer.")
        right, wrong = choice == option_id(question.answer), choice
    else:
        if not (typed and _plain(typed)):
            return Attempt(tried, None, "Type an answer first.")
        right = _plain(typed) in {_plain(value) for value in [question.answer, *question.accept]}
        wrong = f"try-{len(tried) + 1}"
    if right:
        if not tried and not hints:
            return Attempt(tried, "first_try", "Right on the first try.")
        return Attempt(tried, "with_help" if not tried else "missed",
                       "Correct. This question will return soon to reinforce it." if scored
                       else "Correct.")
    tried = [*tried, wrong]
    if len(tried) >= WRONG_TRIES:
        return Attempt(tried, "missed", "The verified answer is highlighted above."
                       if question.kind == "choice" else "The verified answer is shown below.")
    retry = "Not quite. Try another choice" if question.kind == "choice" else "Not quite. Try again"
    return Attempt(tried, None, f"{retry} or open a hint." if scored else f"{retry}.")


def _shown(quote: str) -> str:
    """A quote keeps its card's Markdown so it can be checked; a learner reads it without the marks.
    Single asterisks stay: a quoted file pattern such as *.log needs them."""
    return re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|`([^`]+)`|\[([^\]]+)\]\([^)]*\)",
                  lambda found: next(filter(None, found.groups())), quote)


def sources(found: Published, part: Lesson | Question) -> list[dict[str, str]]:
    """The quotes a lesson or question rests on, without those of cards that changed since."""
    return [{"card": found.card_titles.get(source.card_id, "Card"), "quote": _shown(source.quote)}
            for source in part.sources if source.card_id not in found.changed]


def _new_round(found: Published, own: Progress, focus: str, now: datetime) -> dict:
    return {"id": token_hex(8), "focus": focus, "queue": queue(found, own.marks, focus, now),
            "index": 0, "results": [], "tried": [], "hints": 0, "revealed": False,
            "outcome": None, "due": None, "message": ""}


def _save_round(conn: Connection[DictRow], found: Published, state: dict) -> None:
    conn.execute("""INSERT INTO hive_app.learning_rounds (subject, course_id, state)
                    VALUES (current_setting('hive_app.subject'), %s, %s)
                    ON CONFLICT (subject, course_id) DO UPDATE SET state = EXCLUDED.state""",
                 (found.course_id, Jsonb(state)))


def _advance(state: dict, outcome: str | None) -> None:
    state["results"].append(outcome)
    state.update(index=state["index"] + 1, tried=[], hints=0, revealed=False, outcome=None,
                 due=None, message="")


def practice_round(conn: Connection[DictRow], found: Published, focus: str | None,
                   now: datetime) -> dict:
    """The learner's round, or a new one when they name another focus or a finished one."""
    row = conn.execute("SELECT state FROM hive_app.learning_rounds WHERE course_id = %s FOR UPDATE",
                       (found.course_id,)).fetchone()
    state = row["state"] if row else None
    if state is None or (focus is not None and (state["focus"] != focus
                                                or state["index"] >= len(state["queue"]))):
        state = _new_round(found, progress(conn, found), focus or "due", now)
    live = {question.id for _, question in found.live()}
    # A question paused or removed since the round began is passed over.
    while state["index"] < len(state["queue"]) and state["queue"][state["index"]] not in live:
        _advance(state, None)
    # Nothing was answered and nothing is left: the round began empty or was paused away since.
    if state["index"] >= len(state["queue"]) and not any(state["results"]):
        try:
            state = _new_round(found, progress(conn, found), state["focus"], now)
        except ValueError:      # the focus names a module or lesson the course no longer has
            state = _new_round(found, progress(conn, found), "due", now)
    _save_round(conn, found, state)
    return state


def act(conn: Connection[DictRow], found: Published, round_id: str, index: int, action: str,
        now: datetime, **answer: Any) -> None:
    """Apply one press in the practice round. A press from a stale page changes nothing."""
    state = practice_round(conn, found, None, now)
    if state["id"] != round_id or state["index"] != index or index >= len(state["queue"]):
        return
    _, question = found.question(state["queue"][index])
    if action == "next":
        if state["outcome"]:
            _advance(state, state["outcome"])
    elif state["outcome"]:
        return
    elif action == "hint":
        state.update(hints=min(state["hints"] + 1, len(question.hints)), message="")
    elif action == "reveal":
        state["revealed"] = True
    elif action == "answer":
        if question.kind == "explain" and not state["revealed"]:
            return
        result = attempt(question, state["tried"], state["hints"], **answer)
        state.update(tried=result.tried, message=result.message, outcome=result.outcome)
        if result.outcome:
            due, _ = record_mark(conn, found, question.id, result.outcome, now)
            state["due"] = due.isoformat()
    _save_round(conn, found, state)


def until(due: datetime, now: datetime) -> str:
    seconds = max((due - now).total_seconds(), 0)
    if seconds < 3600:
        count, unit = max(round(seconds / 60), 1), "minute"
    elif seconds < 86400:
        count, unit = round(seconds / 3600), "hour"
    else:
        count, unit = round(seconds / 86400), "day"
        if count == 1:
            return "tomorrow"
    return f"in {count} {unit}{'' if count == 1 else 's'}"


def clock() -> datetime:
    return datetime.now(UTC)


def due_count(conn: Connection[DictRow], corpus: Corpus | None,
              known: Catalogue | None = None) -> int:
    """How many reviews wait across all courses, for the navigation badge. `known` is the whole
    catalogue where a page has read it already, so that no card or course is read twice."""
    now = clock()
    waiting = conn.execute(
        "SELECT course_id, question_id, item_hash FROM hive_app.learning_marks WHERE due <= %s",
        (now,)).fetchall()
    # Reading every card is needed only when something may be due.
    if not waiting:
        return 0
    found = (known or catalogue(conn, corpus, {row["course_id"] for row in waiting})).courses
    live = {(course_id, question.id, question_hash(question))
            for course_id, each in found.items() for _, question in each.live()}
    return sum((row["course_id"], row["question_id"], row["item_hash"]) in live for row in waiting)


def export(conn: Connection[DictRow]) -> dict[str, list[dict]]:
    """Everything kept about the signed-in learner, as JSON values."""
    out: dict[str, list[dict]] = {}
    for table in _TABLES:
        rows = conn.execute(
            f"SELECT * FROM hive_app.{table} WHERE subject = current_setting('hive_app.subject')"
            " ORDER BY course_id").fetchall()
        out[table.removeprefix("learning_")] = [
            {key: value.isoformat() if isinstance(value, datetime) else value
             for key, value in row.items() if key not in ("subject", "item_hash")}
            for row in rows]
    return out


def delete(conn: Connection[DictRow]) -> None:
    for table in _TABLES:
        conn.execute(f"DELETE FROM hive_app.{table} WHERE subject = current_setting('hive_app.subject')")


def flag_totals(conn: Connection[DictRow], found: Mapping[str, Published]) -> list[dict]:
    """Flagged lessons and questions with how many learners flagged each, and no names."""
    conn.execute("SELECT set_config('hive_app.learning_totals', 'yes', true)")
    rows = conn.execute("""SELECT course_id, kind, item_id, item_hash, count(*) AS flags
                             FROM hive_app.learning_flags GROUP BY 1, 2, 3, 4
                            ORDER BY 1, 2, 3""").fetchall()
    conn.execute("SELECT set_config('hive_app.learning_totals', '', true)")
    listed = []
    for row in rows:
        each = found.get(row["course_id"])
        if each is None or _item_hash(each, row["kind"], row["item_id"]) != row["item_hash"]:
            continue
        if row["kind"] == "lesson":
            label = each.course.lessons[row["item_id"]].title
        else:
            label = next(q.prompt for _, q in each.course.questions() if q.id == row["item_id"])
        listed.append({"course": each.title, "course_id": each.course_id, "kind": row["kind"],
                       "item": row["item_id"], "label": label, "flags": row["flags"]})
    return listed
