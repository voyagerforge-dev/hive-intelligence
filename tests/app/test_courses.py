"""Training courses in Hive App. Intent: "create training based on the information of cards": a
course publishes only after a person's level 1 approval, keeps its versions with who changed and
approved each, reaches the export, the outbox or a GitHub pull request, comes back from Git history,
and holds back what quotes a card that changed, while the rest stays open.
"""

import json

import pytest
import yaml
from fastapi.testclient import TestClient
from pydantic import SecretStr

from hive.app import export, git_import
from hive.app.corpus import open_app_corpus
from hive.app.publication import Export, Outbox, ReviewWorker
from hive.app.web import build_http_app
from tests.app.test_history import (
    approve,
    commit,
    git,
    propose_change,
    publish_change,
    repository,
)
from tests.app.test_notes import PROXY_SECRET, tool
from tests.app.test_review import REVIEWER, elapsed, open_card, publish_all
from tests.learn.builders import CAPACITY, COURSE, DRYING, INTAKE, card, course_files

pytest_plugins = ["tests.app.test_notes", "tests.app.test_history"]

CARDS = {"widgets/intake": {"body": INTAKE},
         "widgets/corrections/capacity": {"body": CAPACITY, "corrects": "widgets/intake"},
         "widgets/drying": {"body": DRYING}}
REMOVED = ["lessons/drying.yaml", "practice/drying.yaml"]


def text_of(card_id, **changes):
    header = dict(CARDS[card_id]) | changes
    return card(card_id, header.pop("body"), **header)


def files(change=None):
    data = course_files()
    if change:
        change(data)
    return {name: yaml.safe_dump(value, sort_keys=False) for name, value in data.items()}


def without_drying(data):
    data["course.yaml"]["modules"][0]["lessons"] = ["intake"]
    del data["course.yaml"]["tour"][1]
    for name in REMOVED:
        del data[name]


def submit(client, content, *, course="line-basics", **caller):
    return tool(client, "submit_course", {"project": "cobalt-kites", "product": "widgets", "course": course,
                                          "files": content, "reason": "New starters need this."}, **caller)


def get(client, **arguments):
    return tool(client, "get_course", {"course": "widgets/line-basics", **arguments})


def listed(client):
    return tool(client, "list_courses")["courses"]


def held(client):
    [course] = listed(client)
    return course["changed_cards"], course["paused_questions"], course["updating_lessons"]


def source_cards(client, database, store, outbox):
    publish_change(client, database, store, outbox,
                   [{"card_id": card_id, "content": text_of(card_id)} for card_id in CARDS])


def publish_course(client, database, store, outbox, content):
    identifier = submit(client, content)["id"]
    approve(client, identifier)
    publish_all(database, store, outbox)
    return identifier


def test_a_course_publishes_only_after_a_person_approves_it(hive, tmp_path):
    client, database, store, _ = hive
    folder = tmp_path / "export"
    export.prepare(folder)
    worker = ReviewWorker(store, Export(), export_dir=folder)
    change = propose_change(client, [{"card_id": i, "content": text_of(i)} for i in CARDS])["id"]
    approve(client, change)
    elapsed(database)
    worker.tick()

    content = files()
    filed = submit(client, content)
    assert (filed["course"], filed["state"]) == ("widgets/line-basics", "Needs review")
    elapsed(database)
    worker.tick()
    assert listed(client) == [] and not (folder / COURSE).exists()

    [task] = tool(client, "list_review_tasks", **REVIEWER)["groups"][0]["tasks"]
    assert (task["card_id"], task["kind"]) == (filed["id"], "course")
    page = open_card(client, filed["id"])["card_content_course"]
    assert (page["course"], page["new"], page["files"], page["next_offset"]) == \
        ("widgets/line-basics", True, 5, None)
    assert page["source_cards"] == ["widgets/drying", "widgets/intake"]
    assert (page["newer_version_since_filing"], page["cards_changed_since_filing"]) == (False, {})
    shown = {edit["file"]: edit["diff"].splitlines() for edit in page["edits"]}
    assert "+title: Run the widget line" in shown["course.yaml"]
    approve(client, filed["id"])
    elapsed(database)
    worker.tick()

    assert (folder / COURSE / "lessons/intake.yaml").read_text() == content["lessons/intake.yaml"]
    # Hive writes the fingerprints; the draft had none.
    assert sorted(yaml.safe_load((folder / COURSE / "course.yaml").read_text())["fingerprints"]) == \
        ["widgets/drying", "widgets/intake"]
    [version] = get(client)["versions"]
    assert (version["version"], version["changed_by"], version["source"]) == (1, "fictional-person", "review")
    assert [(a["level"], a["name"]) for a in version["approvals"]] == [(1, "Ribbon Reviewer")]
    [course] = listed(client)
    assert (course["title"], course["lessons"], course["questions"]) == ("Run the widget line", 2, 3)
    assert (course["problems"], *held(client)) == ([], {}, [], [])


def test_an_update_replaces_the_course_in_place_and_keeps_each_version(hive, tmp_path):
    client, database, store, outbox = hive
    source_cards(client, database, store, outbox)
    publish_course(client, database, store, outbox, files())
    assert "reads the same" in submit(client, files())["error"]

    def retitled(data):
        data["lessons/intake.yaml"]["title"] = "Feeding the line"

    outdated = submit(client, files(retitled))["id"]
    update = submit(client, files(without_drying))["id"]
    page = open_card(client, update)["card_content_course"]
    assert {edit["file"]: edit["change"] for edit in page["edits"]} == \
        {"course.yaml": "changed", **{name: "removed" for name in REMOVED}}
    approve(client, update)
    publish_all(database, store, outbox)

    [job] = [job for job in outbox.iterdir() if job.name.endswith(update)]
    assert json.loads((job / "manifest.json").read_text()) == {
        "files": [f"{COURSE}/course.yaml"], "removed": [f"{COURSE}/{name}" for name in REMOVED]}
    current = get(client)
    assert (current["version"], sorted(current["files"])) == \
        (2, ["course.yaml", "lessons/intake.yaml", "practice/intake.yaml"])
    assert sorted(get(client, version=1)["files"]) == sorted(files())
    export.export(store, tmp_path / "out")
    assert sorted(str(path.relative_to(tmp_path / "out" / COURSE))
                  for path in (tmp_path / "out" / COURSE).rglob("*.yaml")) == sorted(current["files"])

    assert open_card(client, outdated)["card_content_course"]["newer_version_since_filing"]
    approve(client, outdated)
    publish_all(database, store, outbox)
    assert "got a new version after this one was filed" in open_card(client, outdated)["publication_error"]
    assert len(get(client)["versions"]) == 2


def test_a_changed_card_holds_back_only_what_quotes_it(hive):
    client, database, store, outbox = hive
    source_cards(client, database, store, outbox)
    publish_course(client, database, store, outbox, files())

    def change(card_id, **edit):
        publish_change(client, database, store, outbox, [{"card_id": card_id, **edit}])

    change("widgets/intake", content=text_of("widgets/intake", tags=["loading"]))
    assert held(client) == ({}, [], [])
    change("widgets/corrections/capacity", content=text_of(
        "widgets/corrections/capacity", body="Since firmware 4.0 the intake tray holds 80 widgets.\n"))
    assert held(client) == ({"widgets/intake": "changed"}, ["tray-count", "tray-lamp"], ["intake"])
    change("widgets/drying", retire=True)
    assert held(client) == ({"widgets/intake": "changed", "widgets/drying": "retired"},
                            ["tray-count", "tray-lamp", "why-dry"], ["intake", "drying"])
    # The published text stays, so the next version starts from it.
    assert get(client)["files"]["lessons/drying.yaml"] == files()["lessons/drying.yaml"]


def test_a_draft_whose_card_changed_after_filing_is_not_published(hive):
    client, database, store, outbox = hive
    source_cards(client, database, store, outbox)
    draft = submit(client, files())["id"]
    publish_change(client, database, store, outbox, [
        {"card_id": "widgets/drying", "content": text_of("widgets/drying", body=DRYING + "Turn them once.\n")}])
    assert open_card(client, draft)["card_content_course"]["cards_changed_since_filing"] == \
        {"widgets/drying": "changed"}
    approve(client, draft)
    publish_all(database, store, outbox)
    assert "A card this course quotes changed" in open_card(client, draft)["publication_error"]
    assert listed(client) == []


def test_a_course_that_fails_its_checks_is_not_filed(hive):
    client, database, store, outbox = hive
    source_cards(client, database, store, outbox)
    publish_change(client, database, store, outbox, [{"card_id": "clients/cobalt-kites/memory/ribbon-bin",
                                                      "content": card("clients/cobalt-kites/memory/ribbon-bin",
                                                                      "Use the blue bin.\n", type="memory",
                                                                      client="cobalt-kites",
                                                                      since="2025-01-01")}])

    def cites_a_client(data):
        data["lessons/drying.yaml"]["sources"] = [
            {"card_id": "clients/cobalt-kites/memory/ribbon-bin", "quote": "Use the blue bin."}]

    assert "client cards cannot be course sources" in submit(client, files(cites_a_client))["error"]
    assert "product slug and a course slug" in submit(client, files(), course="Line basics")["error"]
    assert tool(client, "list_review_tasks", **REVIEWER)["groups"] == []


def test_a_course_may_quote_cards_that_only_the_served_corpus_holds(hive, settings, tmp_path):
    _, database, store, outbox = hive
    for card_id in CARDS:
        path = tmp_path / "concepts" / f"{card_id}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text_of(card_id))
    served = settings.model_copy(update={
        "concepts_dir": str(tmp_path / "concepts"), "connector_proxy_secret": SecretStr(PROXY_SECRET),
        "legacy_project_slugs": {"cobalt-kites"}, "publication_outbox": outbox})
    with TestClient(build_http_app(served), base_url=served.public_origin) as client:
        identifier = submit(client, files())["id"]
        approve(client, identifier)
        elapsed(database)
        ReviewWorker(store, Outbox(outbox), corpus=open_app_corpus(served)).tick()
        assert get(client)["version"] == 1
        assert held(client) == ({}, [], [])


def test_git_history_imports_course_versions(hive, tmp_path):
    client, _, store, _ = hive
    repo = tmp_path / "corpus"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    first = {f"{COURSE}/{name}": text for name, text in files().items()}
    commit(repo, {**first, f"{COURSE}/.notes.yaml": "private: true\n"}, "Add a course", day="01")
    commit(repo, {f"{COURSE}/{name}": None for name in REMOVED}, "Drop drying", day="02")
    assert git_import.import_git(store, repo).versions == 2
    assert git_import.import_git(store, repo).versions == 0

    current = get(client)
    assert (current["version"], sorted(current["files"])) == \
        (2, ["course.yaml", "lessons/intake.yaml", "practice/intake.yaml"])
    assert [(row["summary"], row["source"]) for row in current["versions"]] == \
        [("Drop drying", "import"), ("Add a course", "import")]
    assert get(client, version=1)["files"] == files()


@pytest.mark.parametrize(("held_text", "result"), [("old\n", "pending"), ("edited\n", "differs")])
def test_a_github_course_update_removes_only_the_file_it_reviewed(held_text, result):
    path = f"{COURSE}/lessons/drying.yaml"
    publisher, writes = repository({path: held_text})
    assert publisher.publish("job", {path: None}, {path: "old\n"}) == result
    if result == "pending":
        # GitHub's Git trees API deletes a path whose sha is null.
        assert writes[0][1]["tree"] == [{"path": path, "mode": "100644", "type": "blob", "sha": None}]
    else:
        assert writes == []
