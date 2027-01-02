"""A training course made from reviewed shared cards, and the checks it has to pass.

A course lives at `courses/<product>/<course-slug>/`, beside `concepts/` and never inside it:
`course.yaml`, one `lessons/<slug>.yaml` per lesson and `practice/<slug>.yaml` for a lesson's
questions. Every quote is verbatim from its card or an approved correction of it, and `course.yaml`
holds a fingerprint of what each card said, so that a changed card pauses what was built on it.

No model takes part: the same files and cards always give the same answer.
"""
from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from typing import Annotated, Literal

import yaml
from pydantic import AfterValidator, Field, StringConstraints, ValidationError, model_validator

from hive.core import plain_yaml
from hive.core.corpus import UNREADABLE, split_card
from hive.corpus.manifest import Strict
from hive.serve import lifecycle
from hive.serve.resolver import client_of_id, corrections_by_target

COURSES = "courses"
COURSE_FILE = "course.yaml"
MAX_FILE_CHARS = 200_000
# A course is filed through the connector in one request, which is held to 1,000,000 bytes.
MAX_COURSE_CHARS = 500_000
MAX_FILES = 500
SLUG_PATTERN = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
_SLUG = re.compile(SLUG_PATTERN)
_PART = re.compile(r"(lessons|practice)/([a-z0-9]+(?:-[a-z0-9]+)*)\.yaml")
SOURCE_TYPES = ("concept", "correction")

Slug = Annotated[str, StringConstraints(max_length=64, pattern=SLUG_PATTERN)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


def _one_line(text: str) -> str:
    # A title goes into review prompts and a database column, which a break or a NUL would corrupt.
    if not text.isprintable():
        raise ValueError("use one line of plain text")
    return text


Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240),
                 AfterValidator(_one_line)]
CardId = Annotated[str, StringConstraints(min_length=1, max_length=512)]


class Source(Strict):
    card_id: CardId
    quote: Text


class Module(Strict):
    id: Slug
    title: Line
    summary: Text
    lessons: list[Slug] = Field(min_length=1)


class Stop(Strict):
    """One stop of the guided tour, after Understand-Anything's TourStep: its nodeIds are lessons
    here and its languageLesson is the takeaway."""

    order: int
    title: Line
    description: Text
    lessons: list[Slug] = Field(default_factory=list)
    connects: Text | None = None
    takeaway: Text | None = None
    check: Slug | None = None


class Manifest(Strict):
    number: int = Field(alias="schema")
    title: Line
    scope: Text
    modules: list[Module] = Field(min_length=1)
    tour: list[Stop] = Field(min_length=1)
    # Written by `hive learn stamp` or Hive App, never by hand.
    fingerprints: dict[str, str] = Field(default_factory=dict)


class Section(Strict):
    title: Line
    body: Text


class Lesson(Strict):
    """The three depths a reader picks between: overview, learn and deep dive."""

    title: Line
    minutes: int | None = Field(default=None, ge=1, le=120)
    overview: Text
    learn: list[Section] = Field(min_length=1)
    deep: list[Text] = Field(min_length=1)
    takeaway: Text | None = None
    sources: list[Source] = Field(min_length=1)


class Question(Strict):
    id: Slug
    kind: Literal["choice", "exact", "explain"]
    prompt: Text
    # The right option, the exact value, or a model explanation.
    answer: Text
    wrong: list[Text] = Field(default_factory=list, max_length=5)
    accept: list[Text] = Field(default_factory=list)
    hints: list[Text] = Field(min_length=1)
    sources: list[Source] = Field(min_length=1)

    @model_validator(mode="after")
    def options(self) -> Question:
        if self.kind == "choice":
            if not self.wrong or len({_squash(each) for each in [self.answer, *self.wrong]}) \
                    != len(self.wrong) + 1:
                raise ValueError("a choice question needs 1 to 5 wrong options, all different "
                                 "from each other and from the answer")
        elif self.wrong:
            raise ValueError("only a choice question has wrong options")
        if self.accept and self.kind != "exact":
            raise ValueError("only an exact question has other accepted spellings")
        return self


class Practice(Strict):
    questions: list[Question] = Field(min_length=1)


@dataclass(frozen=True)
class Course:
    manifest: Manifest
    # By slug, in the order the modules list them.
    lessons: dict[str, Lesson]
    practice: dict[str, Practice]

    def questions(self) -> Iterable[tuple[str, Question]]:
        """Each question with the slug of its lesson."""
        for slug in self.lessons:
            for question in self.practice[slug].questions if slug in self.practice else ():
                yield slug, question

    def cited(self) -> list[str]:
        """The ids of the cards that the lessons and questions quote."""
        parts: list[Lesson | Question] = [*self.lessons.values(), *(q for _, q in self.questions())]
        return sorted({source.card_id for part in parts for source in part.sources})


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    # {card id: why what was built on it may no longer hold}
    stale: dict[str, str] = field(default_factory=dict)
    paused: list[str] = field(default_factory=list)
    updating: list[str] = field(default_factory=list)
    # {card id: fingerprint now}, for each cited card that may be a source.
    fingerprints: dict[str, str] = field(default_factory=dict)


def is_slug(value: str) -> bool:
    return len(value) <= 64 and bool(_SLUG.fullmatch(value))


def _squash(text: str) -> str:
    return " ".join(text.split())


def _model[M: Strict](model: type[M], name: str, text: str, errors: list[str]) -> M | None:
    try:
        data = plain_yaml.load(text)
    except (yaml.YAMLError, ValueError, RecursionError, OverflowError) as error:
        errors.append(f"{name}: is not plain YAML: {' '.join(str(error).split())[:200]}")
        return None
    if not isinstance(data, dict):
        errors.append(f"{name}: must be a mapping of keys to values")
        return None
    try:
        return model.model_validate(data)
    except ValidationError as error:
        errors.extend(f"{name}: {'.'.join(str(part) for part in item['loc']) or 'file'}: "
                      f"{item['msg']}" for item in error.errors())
        return None


def parse(files: Mapping[str, str]) -> tuple[Course | None, list[str]]:
    """The course in these files, by path below its folder, and what is wrong with its shape."""
    errors: list[str] = []
    if len(files) > MAX_FILES or sum(len(text) for text in files.values()) > MAX_COURSE_CHARS:
        return None, [f"a course holds at most {MAX_FILES} files and {MAX_COURSE_CHARS} characters"]
    if COURSE_FILE not in files:
        return None, [f"{COURSE_FILE}: there is no such file"]
    parts: dict[str, dict[str, str]] = {"lessons": {}, "practice": {}}
    for name, text in sorted(files.items()):
        if len(text) > MAX_FILE_CHARS or "\x00" in text:
            errors.append(f"{name}: give at most {MAX_FILE_CHARS} characters without NULs")
        elif found := _PART.fullmatch(name):
            if len(found[2]) > 64:
                errors.append(f"{name}: a slug holds at most 64 characters")
            parts[found[1]][found[2]] = text
        elif name != COURSE_FILE:
            errors.append(f"{name}: a course holds {COURSE_FILE}, lessons/<slug>.yaml and "
                          "practice/<slug>.yaml only")
    manifest = _model(Manifest, COURSE_FILE, files[COURSE_FILE], errors)
    lessons = {slug: _model(Lesson, f"lessons/{slug}.yaml", text, errors)
               for slug, text in parts["lessons"].items()}
    practice = {slug: _model(Practice, f"practice/{slug}.yaml", text, errors)
                for slug, text in parts["practice"].items()}
    if errors or manifest is None:
        return None, errors
    listed = [slug for module in manifest.modules for slug in module.lessons]
    course = Course(manifest, {slug: lesson for slug in listed if (lesson := lessons.get(slug))},
                    {slug: each for slug, each in practice.items() if each})
    errors = _links(course, listed, set(lessons), set(practice))
    return (None if errors else course), errors


def _links(course: Course, listed: list[str], lessons: set[str], practice: set[str]) -> list[str]:
    manifest, errors = course.manifest, []

    def repeated(values: Iterable[str]) -> list[str]:
        seen: set[str] = set()
        return sorted({value for value in values if value in seen or seen.add(value)})  # type: ignore[func-returns-value]

    if manifest.number != 1:
        errors.append(f"{COURSE_FILE}: schema {manifest.number} is not supported; this Hive "
                      "supports course schema 1")
    errors += [f"{COURSE_FILE}: two modules have the id {value}"
               for value in repeated(module.id for module in manifest.modules)]
    errors += [f"{COURSE_FILE}: lesson {slug} is listed twice" for slug in repeated(listed)]
    errors += [f"{COURSE_FILE}: there is no lessons/{slug}.yaml for a lesson a module lists"
               for slug in sorted(set(listed) - lessons)]
    errors += [f"lessons/{slug}.yaml: no module lists this lesson"
               for slug in sorted(lessons - set(listed))]
    errors += [f"practice/{slug}.yaml: there is no lesson of that name"
               for slug in sorted(practice - lessons)]
    questions = [question.id for _, question in course.questions()]
    errors += [f"two questions have the id {value}" for value in repeated(questions)]
    order = [stop.order for stop in manifest.tour]
    if order != list(range(1, len(order) + 1)):
        errors.append(f"{COURSE_FILE}: tour stops must be numbered 1 to {len(order)} in the order "
                      f"they are listed, not {order}")
    for stop in manifest.tour:
        errors += [f"{COURSE_FILE}: tour stop {stop.order} links lesson {slug}, which no module "
                   "lists" for slug in stop.lessons if slug not in listed]
        if stop.check and stop.check not in questions:
            errors.append(f"{COURSE_FILE}: tour stop {stop.order} checks question {stop.check}, "
                          "which no practice file holds")
    return errors


@dataclass(frozen=True)
class _Card:
    header: dict
    body: str


def _barred(card_id: str, header: Mapping) -> str | None:
    """Why where a card lives, or whom it belongs to, keeps it out of every course."""
    if client_of_id(card_id) is not None or "client" in header:
        return "client cards cannot be course sources"
    if "db" in card_id.split("/")[:-1]:
        return "database objects cannot be course sources"
    return None


class Cards:
    """The shared cards a course may quote, from the text of each by id.

    Give it every shared card that could correct a cited one: a correction it does not see cannot
    change a fingerprint.
    """

    def __init__(self, texts: Mapping[str, str], day: date | None = None):
        self.day = day or lifecycle.today()
        self.cards: dict[str, _Card] = {}
        self.unreadable: set[str] = set()
        for card_id, text in texts.items():
            try:
                self.cards[card_id] = _Card(*split_card(text))
            except UNREADABLE:
                self.unreadable.add(card_id)
        self.corrections = corrections_by_target(
            [{**card.header, "id": card_id} for card_id, card in self.cards.items()
             if _barred(card_id, card.header) is None])

    def refusal(self, card_id: str) -> tuple[str | None, str | None]:
        """(why no course may quote this card, why a course that quoted it is out of date)."""
        card = self.cards.get(card_id)
        if barred := _barred(card_id, card.header if card else {}):
            return barred, None
        if card_id in self.unreadable:
            return "its header cannot be read", None
        if card is None:
            return "there is no such card", None
        kind = card.header.get("type", "concept")
        if kind not in SOURCE_TYPES:
            return ("only shared concept and correction cards are course sources, not cards of "
                    f"type {kind}"), None
        status = card.header.get("status")
        # A header may hold a list or a mapping here, which a set lookup cannot take.
        ended = isinstance(status, str) and status in lifecycle.ENDED_STATUSES
        if (ended or status == "approved") \
                and lifecycle.exclusion(card.header, self.day) is None:
            return None, None
        if ended:
            return None, "retired" if status == "retired" else "replaced"
        return "it is not an approved card", None

    def texts(self, card_id: str) -> list[str]:
        """The bodies a quote may come from: the card's, then its approved corrections'."""
        corrections = sorted(self.corrections.get(card_id, []))
        return [self.cards[each].body.replace("\r\n", "\n").strip()
                for each in (card_id, *corrections)]

    def fingerprint(self, card_id: str) -> str:
        """Over bodies alone, so that tags, related links and other header edits change nothing."""
        return sha256(json.dumps(self.texts(card_id), ensure_ascii=False).encode()).hexdigest()


def check(course: Course, cards: Cards, *, stamped: bool = True) -> Report:
    """Hold a parsed course against the cards it quotes.

    A card that changed or ended since the course was stamped is not an error: it is `stale`, and
    pauses the questions that quote it. With `stamped` False the stored fingerprints are ignored,
    which is how new ones are made.
    """
    report = Report()
    stored = course.manifest.fingerprints if stamped else {}
    usable: dict[str, list[str]] = {}
    for card_id in course.cited():
        refused, ended = cards.refusal(card_id)
        if refused:
            report.errors.append(f"card {card_id}: {refused}")
            # A stamped card that is no longer a source still has to pause what quotes it.
            if card_id in stored:
                report.stale[card_id] = "no longer a source"
            continue
        if ended:
            if stored.get(card_id):
                report.stale[card_id] = ended
            else:
                report.errors.append(f"card {card_id}: it was {ended}, so nothing new can quote it")
            continue
        report.fingerprints[card_id] = cards.fingerprint(card_id)
        if stamped and card_id not in stored:
            report.errors.append(f"{COURSE_FILE}: no fingerprint of card {card_id}; run "
                                 "`hive learn stamp`")
            report.stale[card_id] = "never stamped"
        if stored.get(card_id, report.fingerprints[card_id]) != report.fingerprints[card_id]:
            report.stale[card_id] = "changed"
        else:
            usable[card_id] = [_squash(text) for text in cards.texts(card_id)]
    report.errors += [f"{COURSE_FILE}: fingerprint of card {card_id}, which nothing quotes"
                      for card_id in sorted(set(stored) - set(course.cited()))]

    def quotes(name: str, sources: list[Source]) -> None:
        report.errors.extend(
            f"{name}: the quote is not in card {source.card_id} or its approved corrections: "
            f"{_squash(source.quote)[:80]!r}"
            for source in sources if source.card_id in usable
            and not any(_squash(source.quote) in text for text in usable[source.card_id]))

    for slug, lesson in course.lessons.items():
        quotes(f"lessons/{slug}.yaml", lesson.sources)
        if any(source.card_id in report.stale for source in lesson.sources):
            report.updating.append(slug)
    for slug, question in course.questions():
        name = f"practice/{slug}.yaml: question {question.id}"
        quotes(name, question.sources)
        if any(source.card_id in report.stale for source in question.sources):
            report.paused.append(question.id)
        if question.kind == "exact" and all(s.card_id in usable for s in question.sources) \
                and not any(_squash(question.answer) in _squash(source.quote)
                            for source in question.sources):
            report.errors.append(f"{name}: the exact answer must appear in its quote")
    return report


def stamp(files: Mapping[str, str],
          fingerprints: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """The course's files with these fingerprints in `course.yaml`, whose comments are not kept,
    and what is wrong with them, since the fingerprints can take a course over its size limits."""
    data = plain_yaml.load(files[COURSE_FILE])
    assert isinstance(data, dict)
    data["fingerprints"] = dict(sorted(fingerprints.items()))
    stamped = {**files, COURSE_FILE: yaml.safe_dump(data, sort_keys=False, allow_unicode=True,
                                                    width=100)}
    return stamped, parse(stamped)[1]
