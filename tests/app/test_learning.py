"""The Learn section of Hive App. Intent: "create training based on the information of cards":
a person takes a published course as a guided tour, lessons and practice, on the web or through
their assistant. Progress is private to that person, administrators included, typed answers are
never stored, FSRS schedules reviews, and a question that quotes a changed card is never due. From the
approved preview: the course page tells a person who may review it of a draft course in review, and
Notes offers the way back to a person who came from Learn.
"""

import re
from datetime import UTC, datetime, timedelta
from html import unescape

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict

from hive.app import learning
from hive.app.db import Identity, Store, initialize
from tests.app.test_courses import files, publish_course, source_cards, submit, text_of
from tests.app.test_history import approve, publish_change
from tests.app.test_notes import tool
from tests.app.test_review import publish_all
from tests.app.test_shell import csrf_from

pytest_plugins = ["tests.app.test_notes", "tests.app.test_history"]

COURSE = "widgets/line-basics"
PAGES = f"/learn/{COURSE}"
TABLES = ("learning_marks", "learning_lessons", "learning_tours", "learning_rounds",
          "learning_flags")
START = datetime(2026, 3, 2, 9, 0, tzinfo=UTC)


class Clock:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now


@pytest.fixture
def studied(hive, database, provider_of, monkeypatch):
    """The widget course published through review, an empty study record and a settable clock."""
    client, _, store, outbox = hive
    with psycopg.connect(database[0]) as admin:
        admin.execute("TRUNCATE " + ", ".join(f"hive_app.{table}" for table in TABLES))
    source_cards(client, database, store, outbox)
    publish_course(client, database, store, outbox, files())
    clock = Clock()
    monkeypatch.setattr(learning, "clock", clock)

    def sign_in(subject="fictional-person", groups=("sample-kites",)):
        client.cookies.clear()
        provider_of.overrides = {"sub": subject}
        provider_of.sign_in(client, list(groups))

    return client, database, store, outbox, clock, sign_in


@pytest.fixture
def provider_of(connector):
    return connector[1]


def rows(database):
    """Every stored row of every learner, read past row-level security."""
    with psycopg.connect(database[0]) as admin:
        return {table: [row[0] for row in admin.execute(
            f"SELECT row_to_json(t)::text FROM hive_app.{table} t")] for table in TABLES}


def form(page):
    return dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)"', page.text))


def choices(page):
    return {unescape(text): value for value, text in re.findall(
        r'name="choice" value="(\w+)"[^>]*><span>([^<]*)</span>', page.text)}


def press(client, action, **fields):
    """One button of the practice round, as the page's own form sends it; returns the next page."""
    page = client.get(f"{PAGES}/practice")
    hidden = form(page)
    sent = client.post(f"{PAGES}/practice", data={
        "csrf": hidden["csrf"], "round_id": hidden["round_id"], "index": hidden["index"],
        "action": action, **fields})
    assert sent.status_code == 303, sent.text
    return client.get(f"{PAGES}/practice")


def status_line(page):
    return re.search(r'role="status">([^<]*)<', page.text)[1]


def mark(client, question, result, **caller):
    return tool(client, "record_practice_mark",
                {"course": COURSE, "question": question, "result": result}, **caller)


def test_a_learner_practices_on_the_web_and_no_typed_answer_is_stored(studied):
    client, database, _, _, _, sign_in = studied
    sign_in()
    assert client.get("/learn").headers["location"] == PAGES

    page = client.get(f"{PAGES}/practice")
    assert "How many widgets fit?" in page.text and "Question 1 of 3" in page.text
    assert "Firmware changed it." not in page.text and "holds 60 widgets" not in page.text
    page = press(client, "answer", typed="zebra-7319")
    assert "Not quite. Try again or open a hint." in page.text and "holds 60 widgets" not in page.text
    # Looked for now: moving to the next question clears what the round holds about this one.
    assert not any("zebra" in row for found in rows(database).values() for row in found)
    page = press(client, "answer", typed=" 60 ")
    # A wrong try counts as missed, which FSRS brings back after its first learning step.
    assert "Correct. This question will return soon to reinforce it." in page.text
    assert "Next review: in 1 minute" in page.text and "holds 60 widgets" in page.text

    page = press(client, "next")
    assert "When do you empty the tray?" in page.text and 'class="tag"' not in page.text
    page = press(client, "answer", choice=choices(page)["Before the lamp turns red"])
    assert "Right on the first try." in page.text and "Next review: in 10 minutes" in page.text

    page = press(client, "next")
    assert "So that they can be packed." not in page.text
    # The learner's own draft has no name, so no browser sends it.
    assert re.search(r"<textarea(?![^>]*\bname=)[^>]*>", page.text)
    page = press(client, "reveal")
    assert "So that they can be packed." in page.text
    page = press(client, "answer", had_it="yes")
    assert "Marked as right." in page.text
    assert "2 of 3 right first time" in press(client, "next").text

    assert len(rows(database)["learning_marks"]) == 3


def test_the_tour_lessons_and_flags_work_and_no_page_lists_the_cards(studied):
    client, database, _, _, _, sign_in = studied
    sign_in()
    course = client.get(PAGES)
    assert "Start guided tour" in course.text and "The intake tray" in course.text

    tour = client.get(f"{PAGES}/tour")
    assert "Load the tray" in tour.text and "Stop 1 of 2" in tour.text
    checked = client.post(f"{PAGES}/tour", data={
        "csrf": csrf_from(tour), "stop": "1", "seed": form(tour)["seed"], "typed": "60"})
    assert "Right on the first try." in checked.text and "holds 60 widgets" in checked.text
    # The check is not scored and has no hints, so its messages promise neither.
    again = {"csrf": csrf_from(tour), "stop": "1", "seed": form(tour)["seed"]}
    wrong = client.post(f"{PAGES}/tour", data=again | {"typed": "61"})
    assert status_line(wrong) == "Not quite. Try again."
    right = client.post(f"{PAGES}/tour", data=again | {"typed": "60", "tried": form(wrong)["tried"]})
    assert status_line(right) == "Correct."
    assert "Resume guided tour (Stop 1 of 2)" in client.get(PAGES).text
    assert "Stop 2 of 2" in client.get(f"{PAGES}/tour?stop=2").text
    assert "Replay guided tour" in client.get(PAGES).text

    lesson = client.get(f"{PAGES}/lessons?lesson=intake")
    assert "The tray holds 60 widgets." in lesson.text
    assert "Widgets wait in the intake tray." in client.get(
        f"{PAGES}/lessons?lesson=intake&lens=overview").text
    assert "Reset the tray counter" in client.get(f"{PAGES}/lessons?lesson=intake&lens=deep").text
    press_lesson = {"csrf": csrf_from(lesson), "lesson": "intake", "done": "yes"}
    assert client.post(f"{PAGES}/lessons", data=press_lesson).status_code == 303
    flag = {"csrf": csrf_from(lesson), "kind": "lesson", "item": "intake", "on": "yes"}
    assert client.post(f"{PAGES}/flag", data=flag).status_code == 303
    lesson = client.get(f"{PAGES}/lessons?lesson=intake")
    assert "Completed" in lesson.text and "Flagged for review" in lesson.text
    assert "1/2" in client.get(f"{PAGES}/progress").text

    for path in (PAGES, f"{PAGES}/tour", f"{PAGES}/lessons", f"{PAGES}/practice",
                 f"{PAGES}/progress"):
        page = client.get(path).text
        assert "widgets/intake" not in page and "widgets/drying" not in page, path
        # A screen reader gets a section's name only from an id that is on the page.
        for named in re.findall(r'aria-labelledby="([^"]+)"', page):
            assert f'id="{named}"' in page, (path, named)
        assert 'href="/cards' not in page and 'href="/knowledge/' not in page, path

    assert client.post(f"{PAGES}/lessons", data=press_lesson | {"csrf": "forged", "done": "no"}
                       ).status_code == 403
    assert len(rows(database)["learning_lessons"]) == 1


def titled(title):
    return files(lambda data: data["course.yaml"].update(title=title))


def test_only_a_person_who_may_review_a_draft_course_is_told_of_it(studied, settings):
    client, database, store, outbox, _, sign_in = studied
    line = "Also in this Hive's course catalog: {} (draft waiting for human review)."
    submit(client, titled("Dryer care"), course="dryer-care")
    newer = submit(client, titled("Dryer upkeep"), course="dryer-care")["id"]
    submit(client, titled("Run the widget line, again"))    # an update of the published course

    def course_page(subject, *groups, path=PAGES):
        sign_in(subject, groups)
        page = client.get(path)
        assert page.status_code == 200
        return unescape(page.text)

    reviewer = ("ribbon-reviewer", "sample-kites", settings.admin_group)
    page = course_page(*reviewer)
    assert page.count("draft waiting for human review") == 1 and line.format("Dryer upkeep") in page
    assert line.format("Dryer upkeep") in course_page(*reviewer, path=f"/projects/cobalt-kites{PAGES}")

    # A member without an approver role, and an approver who is not in the draft's project.
    for other in (("fictional-person", "sample-kites"),
                  ("another-person", "sample-robots", settings.admin_group)):
        page = course_page(*other)
        assert "Dryer" not in page and "waiting for human review" not in page

    approve(client, newer)
    publish_all(database, store, outbox)
    # The earlier filing still waits, but its course is published now.
    assert "waiting for human review" not in course_page(*reviewer)


def test_notes_opened_from_learn_offers_the_way_back(studied):
    client, _, _, _, _, sign_in = studied
    sign_in()

    def notes_link(page):
        return re.search(r'<a href="([^"]*/notes[^"]*)"[^>]*><svg', page)[1]

    def way_back(page):
        found = re.search(r'href="([^"]+)"><svg[^>]*>(?:(?!</svg>).)*</svg> Back to Learn</a>', page, re.DOTALL)
        return found and found[1]

    for prefix in ("", "/projects/cobalt-kites"):
        notes = client.get(notes_link(client.get(f"{prefix}{PAGES}/tour").text)).text
        assert way_back(notes) == f"{prefix}/learn"
        # Every filter of the Notes page keeps the way back.
        filters = re.search(r'aria-label="Filter waiting notes">(.*?)</nav>', notes, re.DOTALL)[1]
        links = [unescape(link) for link in re.findall(r'href="([^"]+)"', filters)]
        assert len(links) == 6
        for link in links:
            assert way_back(client.get(link).text) == f"{prefix}/learn", link

        elsewhere = client.get(f"{prefix}/knowledge").text
        assert way_back(client.get(notes_link(elsewhere)).text) is None


def test_nobody_else_reads_or_changes_a_learners_record(studied, settings):
    client, database, _, _, _, sign_in = studied
    sign_in()
    mark(client, "tray-count", "first_try")
    tool(client, "record_lesson_progress", {"course": COURSE, "lesson": "intake", "tour_stop": 1})
    lesson = client.get(f"{PAGES}/lessons?lesson=intake")
    client.post(f"{PAGES}/flag", data={"csrf": csrf_from(lesson), "kind": "lesson",
                                       "item": "intake", "on": "yes"})

    other = tool(client, "get_learning_progress", {"course": COURSE}, subject="another-person")
    assert (other["lessons"]["read"], other["questions"]["practiced"], other["tour"]["visited"]) \
        == (0, 0, 0)

    sign_in("an-administrator", ("sample-kites", settings.admin_group))
    assert client.get("/learn/export").json() == {
        "marks": [], "lessons": [], "tours": [], "rounds": [], "flags": []}
    overview = client.get("/overview").text
    assert "by 1 learner" in overview and "fictional-person" not in overview

    store = Store(database[1], settings.admin_group)
    admin = Identity("an-administrator", ("sample-kites", settings.admin_group))
    with store.scope(admin) as conn:
        for table in TABLES:
            assert conn.execute(f"SELECT * FROM hive_app.{table}").fetchall() == [], table
            assert conn.execute(f"DELETE FROM hive_app.{table}").rowcount == 0, table
    with pytest.raises(psycopg.errors.InsufficientPrivilege), store.scope(admin) as conn:
        conn.execute("""INSERT INTO hive_app.learning_lessons (subject, course_id, lesson)
                        VALUES ('fictional-person', %s, 'drying')""", (COURSE,))
    assert {table: len(found) for table, found in rows(database).items()} == {
        "learning_marks": 1, "learning_lessons": 1, "learning_tours": 1, "learning_rounds": 0,
        "learning_flags": 1}


def test_a_learner_exports_and_deletes_only_their_own_record(studied):
    client, database, _, _, _, sign_in = studied
    mark(client, "tray-count", "first_try")
    mark(client, "tray-lamp", "missed", subject="another-person")
    sign_in()
    exported = client.get("/learn/export")
    assert exported.headers["content-disposition"] == 'attachment; filename="hive-learning.json"'
    assert [row["question_id"] for row in exported.json()["marks"]] == ["tray-count"]
    assert "fictional-person" not in exported.text

    progress = client.get(f"{PAGES}/progress")
    assert client.post("/learn/delete", data={"csrf": csrf_from(progress)}).status_code == 303
    assert client.get("/learn/export").json()["marks"] == []
    [kept] = rows(database)["learning_marks"]
    assert '"another-person"' in kept


def test_fsrs_schedules_each_result_and_a_changed_question_starts_again(studied):
    client, database, store, outbox, clock, _ = studied

    def asked():
        items = tool(client, "get_due_practice", {"course": COURSE})["questions"]
        return [(item["question"], item["state"]) for item in items]

    assert asked() == [("tray-count", "new"), ("tray-lamp", "new"), ("why-dry", "new")]
    # FSRS's default learning steps are one and ten minutes, and "hard" falls between them.
    expected = {"tray-count": ("first_try", timedelta(minutes=10)),
                "tray-lamp": ("with_help", timedelta(minutes=5, seconds=30)),
                "why-dry": ("missed", timedelta(minutes=1))}
    for question, (result, wait) in expected.items():
        answer = mark(client, question, result)
        assert datetime.fromisoformat(answer["next_due"]) == START + wait, question
        assert answer["mastered"] is False
    assert asked() == []
    clock.now = START + timedelta(minutes=2)
    assert asked() == [("why-dry", "due")]
    clock.now = START + timedelta(hours=1)
    assert asked() == [("why-dry", "due"), ("tray-lamp", "due"), ("tray-count", "due")]

    # A second right answer moves the question into review, days away.
    answer = mark(client, "tray-count", "first_try")
    assert answer["mastered"] is True
    assert datetime.fromisoformat(answer["next_due"]) > clock.now + timedelta(days=1)

    def reworded(data):
        data["practice/intake.yaml"]["questions"][0]["prompt"] = "How many widgets does it hold?"

    publish_course(client, database, store, outbox, files(reworded))
    answer = mark(client, "tray-count", "first_try")
    assert answer["mastered"] is False
    assert datetime.fromisoformat(answer["next_due"]) == clock.now + timedelta(minutes=10)


def test_a_question_that_quotes_a_changed_card_is_never_due(studied):
    client, database, store, outbox, clock, sign_in = studied
    mark(client, "tray-lamp", "missed")
    mark(client, "why-dry", "missed")
    clock.now = START + timedelta(days=1)
    sign_in()
    badge = r'class="nav-count">(\d+)<span class="visually-hidden"> reviews due'
    assert re.search(badge, client.get("/knowledge").text)[1] == "2"

    publish_change(client, database, store, outbox, [{
        "card_id": "widgets/drying", "content": text_of(
            "widgets/drying", body="Dry widgets for 25 minutes before you pack them.\n")}])

    assert re.search(badge, client.get("/knowledge").text)[1] == "1"
    offered = tool(client, "get_due_practice", {"course": COURSE})
    assert [item["question"] for item in offered["questions"]] == ["tray-lamp", "tray-count"]
    assert offered["paused"] == 1
    assert "paused" in mark(client, "why-dry", "first_try")["error"]
    assert "1 question is paused" in client.get(PAGES).text
    lesson = client.get(f"{PAGES}/lessons?lesson=drying").text
    assert "The lesson is being updated." in lesson
    assert "before you pack them." not in lesson


def test_marks_on_paused_questions_do_not_count_against_the_new_ones(studied):
    client, database, store, outbox, _, sign_in = studied
    mark(client, "tray-lamp", "first_try")
    mark(client, "why-dry", "first_try")
    publish_change(client, database, store, outbox, [{
        "card_id": "widgets/drying", "content": text_of(
            "widgets/drying", body="Dry widgets for 25 minutes before you pack them.\n")}])
    sign_in()

    # Nothing is due, and of the two questions that can be asked one was never practiced.
    assert "Practice new questions" in client.get(PAGES).text
    mark(client, "tray-count", "first_try")
    assert "Practice new questions" not in client.get(PAGES).text


def test_a_saved_round_with_nothing_to_ask_is_built_again(studied):
    client, database, store, outbox, clock, sign_in = studied
    for question in ("tray-count", "tray-lamp", "why-dry"):
        mark(client, question, "first_try")
    sign_in()
    assert "Nothing to practice here now" in client.get(f"{PAGES}/practice").text

    # The Practice tab names no focus, and reviews have fallen due since the empty round was saved.
    clock.now = START + timedelta(days=1)
    assert "Question 1 of 3" in client.get(f"{PAGES}/practice").text

    assert "Question 1 of 1" in client.get(f"{PAGES}/practice?focus=lesson:drying").text
    publish_change(client, database, store, outbox, [{
        "card_id": "widgets/drying", "content": text_of(
            "widgets/drying", body="Dry widgets for 25 minutes before you pack them.\n")}])
    sign_in()
    page = client.get(f"{PAGES}/practice").text
    assert "These questions are paused while a card they quote is updated." in page
    assert "right first time" not in page


def test_running_init_db_again_adds_the_tables_to_an_existing_database(studied, settings):
    client, database, _, _, _, _ = studied
    with psycopg.connect(database[0]) as admin:
        admin.execute("DROP TABLE " + ", ".join(f"hive_app.{table}" for table in TABLES))
    role = conninfo_to_dict(database[1])["user"]
    initialize(database[0], role)
    mark(client, "tray-count", "first_try")
    initialize(database[0], role)
    assert len(rows(database)["learning_marks"]) == 1
    with psycopg.connect(database[0]) as admin:
        forced = admin.execute(
            """SELECT relname FROM pg_class WHERE relrowsecurity AND relforcerowsecurity
                AND relname LIKE 'learning\\_%' ORDER BY relname""").fetchall()
    assert [row[0] for row in forced] == sorted(TABLES)
