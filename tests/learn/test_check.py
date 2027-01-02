"""`hive learn check` and `stamp` hold courses to the reviewed shared cards they quote.

Intent: courses are made only from approved shared concept and correction cards, every quote is
verbatim in its card or an approved correction, tour and lesson links hold, and a changed or retired
card pauses just what quotes it. Tag and related-link edits pause nothing.
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from hive.cli import main
from hive.learn.course import Cards
from tests.corpus.builders import write

from .builders import (
    CAPACITY,
    COURSE,
    DRYING,
    INTAKE,
    card,
    cards,
    course_files,
    nearly_full,
    put,
    put_course,
)


def learn(*args: str) -> int:
    return main(["learn", *args])


@pytest.fixture
def root(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    cards(tmp_path)
    put_course(tmp_path, course_files())
    assert learn("stamp", str(tmp_path), "widgets/line-basics") == 0
    capsys.readouterr()
    return tmp_path


def test_a_course_quoting_cards_and_their_corrections_passes(root, capsys):
    assert learn("check", str(root)) == 0
    out = capsys.readouterr()
    assert out.out == (f"{COURSE}: ok, 2 lessons, 3 questions, 2 tour stops\n"
                       "learn check: 1 course, 0 paused in part, 0 errors\n")
    assert out.err == ""


def test_a_course_without_fingerprints_is_refused(tmp_path, capsys):
    cards(tmp_path)
    put_course(tmp_path, course_files())
    assert learn("check", str(tmp_path)) == 1
    assert "no fingerprint of card widgets/drying; run `hive learn stamp`" in capsys.readouterr().err


def source(card_id: str, quote: str) -> Callable[[dict], None]:
    def change(files: dict) -> None:
        files["lessons/drying.yaml"]["sources"] = [{"card_id": card_id, "quote": quote}]
    return change


def edit(name: str, change: Callable[[dict], object]) -> Callable[[dict], None]:
    return lambda files: change(files[name]) and None


DRY = "lessons/drying.yaml: the quote is not in card"

REFUSED = {
    "unknown card": (source("widgets/nowhere", "x"), "card widgets/nowhere: there is no such card"),
    "draft card": (source("widgets/draft-rule", "Widgets may be stacked."),
                   "card widgets/draft-rule: it is not an approved card"),
    "retired card": (source("widgets/old-rule", "counted by hand"),
                     "card widgets/old-rule: it was retired, so nothing new can quote it"),
    "client card": (source("clients/acme/memory/bin-colour", "Acme uses blue bins."),
                    "card clients/acme/memory/bin-colour: client cards cannot be course sources"),
    "status that is a list": (source("widgets/odd-rule", "Labels face outward."),
                              "card widgets/odd-rule: it is not an approved card"),
    "memory": (source("widgets/night-shift", "starts at ten"),
               ("card widgets/night-shift: only shared concept and correction cards are course "
                "sources, not cards of type memory")),
    "issue": (source("widgets/jam", "A jam stopped"), "not cards of type issue"),
    "database object": (source("widgets/orders", "The orders table."),
                        "not cards of type dbobject"),
    "database object folder": (source("widgets/db/tables/orders", "The orders table."),
                               "database objects cannot be course sources"),
    "quote not in the card": (source("widgets/drying", "Dry widgets for 30 minutes"), DRY),
    "quote only in the header": (source("widgets/drying", "A widget fact"), DRY),
    "quote of another card": (source("widgets/drying", "Since firmware 3.2"), DRY),
    "exact answer not in its quote": (
        edit("practice/intake.yaml", lambda f: f["questions"][0].update(answer="40")),
        "question tray-count: the exact answer must appear in its quote"),
    "tour gap": (edit("course.yaml", lambda f: f["tour"][1].update(order=3)),
                 "tour stops must be numbered 1 to 2 in the order they are listed, not [1, 3]"),
    "tour lesson missing": (edit("course.yaml", lambda f: f["tour"][1].update(lessons=["wrap"])),
                            "tour stop 2 links lesson wrap, which no module lists"),
    "module lesson missing": (
        edit("course.yaml", lambda f: f["modules"][0]["lessons"].append("wrap")),
        "there is no lessons/wrap.yaml for a lesson a module lists"),
    "lesson in no module": (
        lambda files: files.update({"lessons/wrap.yaml": files["lessons/drying.yaml"]}),
        "lessons/wrap.yaml: no module lists this lesson"),
    "practice without lesson": (
        lambda files: files.update({"practice/wrap.yaml": files["practice/drying.yaml"]}),
        "practice/wrap.yaml: there is no lesson of that name"),
    "quick check without question": (
        edit("course.yaml", lambda f: f["tour"][0].update(check="gone")),
        "tour stop 1 checks question gone, which no practice file holds"),
    "question id twice": (
        edit("practice/drying.yaml", lambda f: f["questions"][0].update(id="tray-lamp")),
        "two questions have the id tray-lamp"),
    "choice without wrong options": (
        edit("practice/intake.yaml", lambda f: f["questions"][1].pop("wrong")),
        "a choice question needs 1 to 5 wrong options"),
    "lesson without sources": (edit("lessons/drying.yaml", lambda f: f.update(sources=[])),
                               "lessons/drying.yaml: sources: List should have at least 1 item"),
    "mistyped key": (edit("lessons/drying.yaml", lambda f: f.update(takaway="Dry.")),
                     "lessons/drying.yaml: takaway: Extra inputs are not permitted"),
    "stray file": (lambda files: files.update({"notes.yaml": {}}),
                   ("notes.yaml: a course holds course.yaml, lessons/<slug>.yaml and "
                    "practice/<slug>.yaml only")),
}


@pytest.mark.parametrize("change, message", REFUSED.values(), ids=REFUSED.keys())
def test_a_broken_course_is_refused_by_name(root, capsys, change, message):
    files = course_files()
    change(files)
    put_course(root, files)
    # Stamping what can be stamped shows each refusal is not only a missing fingerprint.
    learn("stamp", str(root), "widgets/line-basics")
    capsys.readouterr()
    assert learn("check", str(root)) == 1
    assert message in capsys.readouterr().err


def test_a_quote_from_an_unapproved_correction_is_refused(root, capsys):
    put(root, "widgets/corrections/capacity", CAPACITY, corrects="widgets/intake", status="draft")
    assert learn("stamp", str(root), "widgets/line-basics") == 1
    assert "the quote is not in card widgets/intake" in capsys.readouterr().err


def test_quotes_match_across_line_breaks_and_spacing(root, capsys):
    put(root, "widgets/drying", "Dry widgets\nfor   20 minutes at 45 degrees before you pack "
                                "them.\n")
    assert learn("stamp", str(root), "widgets/line-basics") == 0


def test_a_repeated_key_is_not_read_as_its_last_value(root, capsys):
    path = root / COURSE / "lessons/drying.yaml"
    path.write_text(path.read_text() + "title: Another\n")
    assert learn("check", str(root)) == 1
    assert "lessons/drying.yaml: is not plain YAML: Use unique text keys." in capsys.readouterr().err


def test_a_course_outside_its_place_is_refused(root, capsys):
    write(root, "courses/widgets/course.yaml", "schema: 1\n")
    assert learn("check", str(root)) == 1
    assert ("courses/widgets/course.yaml: courses live at "
            "courses/<product>/<course-slug>/course.yaml") in capsys.readouterr().err


def test_tags_and_related_links_pause_nothing(root, capsys):
    put(root, "widgets/intake", INTAKE, tags=["tray", "counting"], related=["widgets/drying"],
        title="Intake tray")
    assert learn("check", str(root)) == 0


INTAKE_PAUSED = ("FAIL: {course}: cards changed since the course was stamped: widgets/intake "
                 "({why})\nFAIL: {course}: paused questions: tray-count, tray-lamp\n"
                 "FAIL: {course}: updating lessons: intake\n")

CHANGES = {
    "body": (lambda root: put(root, "widgets/intake", INTAKE.replace("red", "amber")), "changed"),
    "new correction": (lambda root: put(root, "widgets/corrections/lamp", "The lamp is amber.\n",
                                        corrects="widgets/intake"), "changed"),
    "correction text": (lambda root: put(root, "widgets/corrections/capacity",
                                         CAPACITY.replace("60", "70"),
                                         corrects="widgets/intake"), "changed"),
    "retired": (lambda root: put(root, "widgets/intake", INTAKE, status="retired",
                                 until="2026-09-01"), "retired"),
    "replaced": (lambda root: put(root, "widgets/intake", INTAKE, status="superseded",
                                  until="2026-09-01"), "replaced"),
}


@pytest.mark.parametrize("change, why", CHANGES.values(), ids=CHANGES.keys())
def test_a_changed_card_pauses_only_what_quotes_it(root, capsys, change, why):
    change(root)
    assert learn("check", str(root)) == 1
    assert capsys.readouterr().err == INTAKE_PAUSED.format(course=COURSE, why=why)


def test_a_corpus_check_can_report_the_pause_and_pass(root, capsys):
    put(root, "widgets/drying", DRYING.replace("20", "25"))
    assert learn("check", "--allow-stale", str(root)) == 0
    out = capsys.readouterr()
    assert (f"PAUSED: {COURSE}: paused questions: why-dry\n"
            f"PAUSED: {COURSE}: updating lessons: drying\n") in out.err
    assert "learn check: 1 course, 1 paused in part, 0 errors\n" in out.out


def test_stamp_refuses_a_quote_the_card_no_longer_holds(root, capsys):
    put(root, "widgets/drying", DRYING.replace("20 minutes", "25 minutes"))
    before = (root / COURSE / "course.yaml").read_text()
    assert learn("stamp", str(root), "widgets/line-basics") == 1
    assert (root / COURSE / "course.yaml").read_text() == before


@pytest.mark.parametrize("value", ["", "missing"])
def test_a_folder_that_is_no_corpus_is_refused_by_name(tmp_path, value):
    with pytest.raises(SystemExit, match="^corpus_dir"):
        learn("check", str(tmp_path / value) if value else "")


def test_a_folder_without_concepts_is_refused(tmp_path):
    with pytest.raises(SystemExit, match="holds no concepts/ folder"):
        learn("check", str(tmp_path))


def test_a_stamped_card_that_is_deleted_still_pauses_what_quotes_it(root, capsys):
    (root / "concepts/widgets/drying.md").unlink()
    assert learn("check", "--allow-stale", str(root)) == 1
    err = capsys.readouterr().err
    assert "card widgets/drying: there is no such card" in err
    assert f"{COURSE}: paused questions: why-dry\n" in err


@pytest.mark.parametrize(("card_id", "header"), [
    ("widgets/corrections/acme-drying", {"client": "acme"}),
    # The folder walk leaves db/ out; the cards Hive App passes in come from its history.
    ("widgets/db/corrections/drying", {}),
])
def test_a_correction_that_is_no_source_adds_nothing_to_its_card(card_id, header):
    correction = card(card_id, "Dry widgets for 45 minutes.\n", corrects="widgets/drying", **header)
    given = Cards({"widgets/drying": card("widgets/drying", DRYING), card_id: correction})
    assert given.texts("widgets/drying") == [DRYING.strip()]


def test_stamp_refuses_a_course_that_holds_a_link(root, capsys):
    held = root / COURSE / "practice/drying.yaml"
    held.rename(root / "drying.yaml")
    held.symlink_to(root / "drying.yaml")
    manifest = (root / COURSE / "course.yaml").read_text()
    assert learn("stamp", str(root), "widgets/line-basics") == 1
    assert f"{COURSE}/practice/drying.yaml: a course holds files, not links" in capsys.readouterr().err
    assert (root / COURSE / "course.yaml").read_text() == manifest


@pytest.mark.parametrize("target", ["moved", "gone"])
def test_a_linked_courses_folder_is_refused(root, capsys, target):
    (root / "courses").rename(root / "moved")
    (root / "courses").symlink_to(root / target)
    assert learn("check", str(root)) == 1
    assert "courses: must be a folder, not a link or a file" in capsys.readouterr().err


def test_stamp_refuses_fingerprints_that_take_a_course_over_its_size_limit(root, capsys):
    files = course_files()
    nearly_full(files)
    put_course(root, files)
    manifest = (root / COURSE / "course.yaml").read_text()
    assert learn("stamp", str(root), "widgets/line-basics") == 1
    assert "course.yaml: give at most 200000 characters" in capsys.readouterr().err
    assert (root / COURSE / "course.yaml").read_text() == manifest
