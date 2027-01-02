"""Hive App as the only record of reviewed cards: "Keep every published version with who changed
it, who approved it and when; compare any two versions; restore an earlier version through review;
and let one reviewed change cover many cards, beyond today's batch of 25. Run the corrections and
memory checks before publishing. Add a deterministic export of all current cards as plain Markdown
folders that the search server and index read, and an import that keeps existing Git history as
versions. Publishing to an outbox or a GitHub pull request stays supported for other users."
"""

import base64
import json
import os
import subprocess
from argparse import Namespace
from datetime import UTC, datetime
from html import unescape

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from hive.app import changes, corpus_checks, export, git_import, history
from hive.app.cli import propose
from hive.app.db import Identity, Store, initialize
from hive.app.publication import Export, GitHub, Outbox, ReviewWorker
from hive.app.web import build_http_app
from hive.serve.tools import find_concepts, get_card_text
from tests.app.test_notes import PROXY_SECRET, tool
from tests.app.test_review import REVIEWER, decide, elapsed, file, open_card, publish_all
from tests.app.test_shell import Provider

pytest_plugins = ["tests.app.test_notes"]

MEMBER = Identity("fictional-person", ("sample-kites",))
MEMORY = "clients/cobalt-kites/memory/ribbon-bin"
CONCEPT = "paper-craft/folding-tolerance"


def concept(title, text, *, kind="concept", status="approved", extra=""):
    return (f"---\ntype: {kind}\ntitle: {title}\ndescription: An invented observation.\n"
            f"status: {status}\n{extra}---\n\n{text}\n")


def memory(title, text, *, extra=""):
    return concept(title, text, kind="memory", extra=f"client: cobalt-kites\n{extra}")


def propose_change(client, edits, *, title="Update the practice cards", **caller):
    return tool(client, "propose_change", {"project": "cobalt-kites", "title": title,
                                           "reason": "The invented practice changed.",
                                           "edits": edits}, **caller)


def approve(client, identifier):
    assert "decision_id" in decide(client, identifier, open_card(client, identifier))


def publish_change(client, database, store, outbox, edits, **options):
    identifier = propose_change(client, edits, **options)["id"]
    approve(client, identifier)
    publish_all(database, store, outbox)
    return identifier


def history_of(client, card_id):
    return tool(client, "card_history", {"card_id": card_id})["versions"]


def history_of_error(client, card_id):
    return tool(client, "card_history", {"card_id": card_id}).get("error")


def read(client, card_id, version):
    return tool(client, "card_history", {"card_id": card_id, "version": version})["card_content"]


@pytest.fixture
def hive(connector, database, settings, tmp_path):
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    return connector[0], database, Store(database[1], settings.admin_group), outbox


def test_every_publication_keeps_who_changed_and_approved_it_and_restores_through_review(hive):
    client, database, store, outbox = hive
    note = file(client, "Put the practice ribbon in the blue bin.")
    approve(client, note)
    assert history_of_error(client, f"clients/cobalt-kites/memory/note-{note}")
    before = datetime.now(UTC)
    publish_all(database, store, outbox)
    card_id = f"clients/cobalt-kites/memory/note-{note}"
    [first] = history_of(client, card_id)
    assert first["changed_by"] == "fictional-person"
    assert [(a["level"], a["name"]) for a in first["approvals"]] == [(1, "Ribbon Reviewer")]
    assert before <= datetime.fromisoformat(first["published_at"]) <= datetime.now(UTC)

    green = memory("Invented ribbon procedure", "Put the practice ribbon in the green bin.",
                   extra="since: 2025-01-01\n")
    publish_change(client, database, store, outbox, [{"card_id": card_id, "content": green}])
    newest, oldest = history_of(client, card_id)
    # Each card counts its own versions.
    assert (newest["current"], newest["version"], oldest["version"]) == (True, 2, 1)
    difference = tool(client, "compare_card_versions", {
        "card_id": card_id, "from_version": oldest["version"], "to_version": newest["version"],
    })["card_content_diff"].splitlines()
    assert "-Put the practice ribbon in the blue bin." in difference
    assert "+Put the practice ribbon in the green bin." in difference
    # The sign-in subject stays out of what readers see.
    assert "submitted_by" not in read(client, card_id, oldest["version"])

    restore = propose_change(client, [{"card_id": card_id, "restore_version": oldest["version"]}])["id"]
    assert len(history_of(client, card_id)) == 2, "nothing changes before review"
    approve(client, restore)
    publish_all(database, store, outbox)
    versions = history_of(client, card_id)
    assert len(versions) == 3
    assert read(client, card_id, versions[0]["version"]) == read(client, card_id, first["version"])
    assert versions[0]["approvals"][0]["name"] == "Ribbon Reviewer"
    # Reads of the project follow the restored text.
    [current] = tool(client, "get_project_state", {"project": "cobalt-kites"})["current"]
    assert "blue bin" in current["card"]


def test_history_can_only_grow(hive):
    client, database, store, outbox = hive
    publish_change(client, database, store, outbox,
                   [{"card_id": CONCEPT, "content": concept("Folding", "Fold within one unit.")}])
    for statement in ("UPDATE hive_app.card_versions SET content='x'", "DELETE FROM hive_app.card_versions"):
        with psycopg.connect(database[1]) as runtime, pytest.raises(psycopg.errors.InsufficientPrivilege):
            runtime.execute(statement)


def test_one_review_publishes_more_than_a_batch_of_cards_together(hive):
    client, database, store, outbox = hive
    edits = [{"card_id": f"paper-craft/step-{n:02}", "content": concept(f"Step {n}", f"Do step {n}.")}
             for n in range(30)]
    change = propose_change(client, edits)["id"]
    [task] = tool(client, "list_review_tasks", **REVIEWER)["groups"][0]["tasks"]
    assert (task["card_id"], task["kind"]) == (change, "change")
    card = open_card(client, change)
    page = card["card_content_change"]
    assert (page["cards"], page["next_offset"]) == (30, None)
    assert "+Do step 7." in page["edits"][7]["diff"].splitlines()
    assert "decision_id" in decide(client, change, card)
    publish_all(database, store, outbox)
    [job] = outbox.iterdir()
    assert len(list(job.glob("concepts/paper-craft/step-*.md"))) == 30
    assert len(history_of(client, "paper-craft/step-29")) == 1


def test_a_long_change_is_shown_in_whole_pages(hive):
    client = hive[0]
    long = "\n".join(f"Invented line {n}." for n in range(1500))
    change = propose_change(client, [{"card_id": f"paper-craft/long-{n}",
                                      "content": concept(f"Long {n}", long)} for n in range(3)])["id"]
    first = open_card(client, change)["card_content_change"]
    assert [edit["card_id"] for edit in first["edits"]] == ["paper-craft/long-0"]
    assert first["next_offset"] == 1
    last = tool(client, "get_review_card", {"card_id": change, "offset": 2}, **REVIEWER)["card_content_change"]
    assert last["next_offset"] is None
    assert "+Invented line 1499." in last["edits"][0]["diff"].splitlines()


def test_a_change_filed_before_another_publication_publishes_none_of_its_cards(hive):
    client, database, store, outbox = hive
    ids = ["paper-craft/one", "paper-craft/two"]
    publish_change(client, database, store, outbox,
                   [{"card_id": i, "content": concept(i, "First text.")} for i in ids])
    stale = propose_change(client, [{"card_id": i, "content": concept(i, "Stale text.")} for i in ids])["id"]
    publish_change(client, database, store, outbox,
                   [{"card_id": ids[1], "content": concept(ids[1], "Newer text.")}])
    assert open_card(client, stale)["card_content_change"]["changed_since_filing"] == [ids[1]]
    approve(client, stale)
    publish_all(database, store, outbox)
    assert len(history_of(client, ids[0])) == 1
    assert "changed after it was filed" in open_card(client, stale)["publication_error"]


def test_the_corrections_and_memory_checks_run_before_publishing(hive):
    client, database, store, outbox = hive
    old = "clients/cobalt-kites/memory/old-bin"
    publish_change(client, database, store, outbox,
                   [{"card_id": old, "content": memory("Old bin", "Use the red bin.", extra="since: 2025-01-01\n")}])
    # A correction of nothing, and a memory that replaces one but leaves it approved.
    bad = propose_change(client, [
        {"card_id": "paper-craft/corrections/angle", "content": concept(
            "Angle", "Fold at a right angle.", kind="correction")},
        {"card_id": MEMORY, "content": memory("Bin", "Use the blue bin.",
                                              extra=f"since: 2025-01-01\nsupersedes: [{old}]\n")},
    ])["id"]
    checks = open_card(client, bad)["card_content_corpus_checks"]
    assert any("dangling corrects target" in error for error in checks["errors"])
    assert f"{old}: superseded by an active memory but still status: approved" in checks["errors"]
    approve(client, bad)
    jobs = len(list(outbox.iterdir()))
    publish_all(database, store, outbox)
    assert len(list(outbox.iterdir())) == jobs
    assert history_of_error(client, MEMORY)
    assert "corpus checks" in open_card(client, bad)["publication_error"]


def test_private_data_added_by_a_change_blocks_it_until_a_reviewer_clears_it(hive):
    client, database, store, outbox = hive
    change = propose_change(client, [{"card_id": CONCEPT, "content": concept(
        "Folding", "Ask maker@example.invalid for the jig.")}])["id"]
    card = open_card(client, change)
    assert [check["kind"] for check in card["rule_checks"]] == ["private_data"]
    assert "error" in decide(client, change, card)
    assert "decision_id" in decide(client, change, card, action="change", wrong_findings=["private_data"])
    elapsed(database)
    ReviewWorker(store, Outbox(outbox)).tick()
    assert open_card(client, change)["rule_checks"] == []
    approve(client, change)
    publish_all(database, store, outbox)
    assert len(history_of(client, CONCEPT)) == 1


def test_a_change_cannot_reach_another_projects_cards(hive):
    client = hive[0]
    reply = propose_change(client, [{"card_id": "clients/plum-robots/memory/arm",
                                     "content": memory("Arm", "Invented.")}])
    assert "only its own" in reply["error"]


def test_a_change_to_shared_cards_needs_a_persons_level_one_approval(hive):
    client, database, store, outbox = hive
    change = propose_change(client, [{"card_id": CONCEPT, "content": concept("Folding", "Fold.")}])["id"]
    approve(client, change)
    with psycopg.connect(database[0]) as owner:
        owner.execute("UPDATE hive_app.approval_decisions SET confirmation=NULL")
    publish_all(database, store, outbox)
    assert history_of_error(client, CONCEPT)
    assert open_card(client, change)["publication_error"] == "Shared cards require a person's level 1 approval."


def test_a_change_writes_only_cards_that_search_can_return(hive):
    client = hive[0]
    for card_id, content, reason in (
        ("clients/cobalt-kites/memory/index", memory("Index", "Invented."), "index pages and logs"),
        ("paper-craft/log", concept("Log", "Invented."), "index pages and logs"),
        ("paper-craft/glue", concept("Glue", "Invented.", kind="reference"), "set type: concept"),
    ):
        reply = propose_change(client, [{"card_id": card_id, "content": content}])
        assert reason in reply["error"], card_id


def test_the_checks_do_not_hold_the_review_queue(hive, monkeypatch):
    client, database, store, outbox = hive
    held = []
    checks = corpus_checks.findings

    def probe(*args, **kwargs):
        with psycopg.connect(database[0]) as other:
            [free] = other.execute("SELECT pg_try_advisory_xact_lock(%s)", (history.LOCK,)).fetchone()
        held.append(not free)
        return checks(*args, **kwargs)

    monkeypatch.setattr(corpus_checks, "findings", probe)
    # Opening the card to approve it checks once, and publishing it checks once.
    publish_change(client, database, store, outbox,
                   [{"card_id": CONCEPT, "content": concept("Folding", "Fold.")}])
    assert held == [False, False]


def test_the_export_holds_current_cards_and_search_reads_them(hive, settings, tmp_path):
    client, database, store, _ = hive
    folder = tmp_path / "cards"
    export.prepare(folder)
    worker = ReviewWorker(store, Export(), export_dir=folder)

    def publish(edits):
        change = propose_change(client, edits)["id"]
        approve(client, change)
        elapsed(database)
        worker.tick()

    publish([{"card_id": CONCEPT, "content": concept("Folding tolerance", "Fold within one unit.")},
             {"card_id": "paper-craft/glue", "content": concept("Glue smear", "Wipe glue early.")},
             {"card_id": MEMORY, "content": memory("Ribbon bin", "Use the blue bin.", extra="since: 2025-01-01\n")}])
    assert (folder / "clients/cobalt-kites/memory/ribbon-bin.md").is_file()
    # A correction of no card: without a served corpus only an export can tell.
    publish([{"card_id": "paper-craft/corrections/fold", "content": concept(
        "Fold", "Fold twice.", kind="correction", extra="corrects: paper-craft/nowhere\n")}])
    assert not (folder / "concepts/paper-craft/corrections/fold.md").exists()
    # Intent: a card that Hive App ends stays traceable outside it. A server that reads the export
    # still answers for the card, and its search leaves the card out.
    publish([{"card_id": "paper-craft/glue", "retire": True},
             {"card_id": CONCEPT, "content": concept("Folding tolerance", "Fold within one unit.",
                                                     status="superseded", extra="until: 2026-01-02\n")},
             {"card_id": "paper-craft/fold-tighter", "content": concept(
                 "Folding tolerance", "Fold within half a unit.", extra=f"supersedes: [{CONCEPT}]\n")}])

    found = find_concepts(folder / "concepts", "folding tolerance glue smear", folder / "clients",
                          client="cobalt-kites")
    assert [hit["id"] for hit in found] == ["paper-craft/fold-tighter"]
    retired = get_card_text(folder / "concepts", "paper-craft/glue", folder / "clients")
    assert "Wipe glue early." in retired and "it was retired." in retired
    replaced = get_card_text(folder / "concepts", CONCEPT, folder / "clients")
    assert "Fold within one unit." in replaced and "Read instead: `paper-craft/fold-tighter`." in replaced

    def bytes_of(root):
        return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    again = tmp_path / "again"
    export.export(store, again)
    assert bytes_of(again) == bytes_of(folder)
    unchanged = (folder / "concepts/paper-craft/folding-tolerance.md").stat().st_mtime_ns
    assert export.export(store, folder) == (0, 0)
    assert (folder / "concepts/paper-craft/folding-tolerance.md").stat().st_mtime_ns == unchanged

    (tmp_path / "notes").mkdir()
    (tmp_path / "notes/mine.md").write_text("Keep me.")
    with pytest.raises(ValueError, match="not a Hive export"):
        export.export(store, tmp_path / "notes")


def git(repo, *args, day="01"):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    stamp = f"2026-03-{day}T10:00:00+00:00"
    env |= {"GIT_AUTHOR_NAME": "Ada Fern", "GIT_AUTHOR_EMAIL": "ada@example.invalid",
            "GIT_COMMITTER_NAME": "Ada Fern", "GIT_COMMITTER_EMAIL": "ada@example.invalid",
            "GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}
    subprocess.run(["git", "-C", str(repo), *args], check=True, env=env, capture_output=True)


def commit(repo, files, subject, *, day):
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-m", subject, day=day)


def test_git_history_imports_as_versions(hive, tmp_path):
    client, _, store, _ = hive
    repo = tmp_path / "corpus"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    loose, tight = concept("Folding", "Fold within two units."), concept("Folding", "Fold within one unit.")
    commit(repo, {f"concepts/{CONCEPT}.md": loose, "concepts/paper-craft/smear.md": concept("Smear", "Wipe."),
                  "concepts/paper-craft/index.md": "# Index\n", "concepts/paper-craft/db/table.md": tight,
                  "concepts/guide.md": concept("Guide", "Start here.")}, "Add cards", day="01")
    commit(repo, {f"concepts/{CONCEPT}.md": tight}, "Tighten the tolerance", day="02")
    git(repo, "switch", "-q", "-c", "side")
    commit(repo, {"clients/cobalt-kites/memory/ribbon-bin.md": memory("Bin", "Blue bin.")}, "Draft", day="03")
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "side", "-m", "Merge the ribbon note", day="04")
    commit(repo, {"concepts/paper-craft/smear.md": None}, "Drop the smear card", day="05")

    result = git_import.import_git(store, repo)
    assert (result.versions, result.skipped) == (6, [])
    newest, oldest = history_of(client, CONCEPT)
    assert (newest["changed_by"], newest["summary"], newest["source"]) == ("Ada Fern", "Tighten the tolerance", "import")
    assert datetime.fromisoformat(newest["published_at"]) == datetime(2026, 3, 2, 10, tzinfo=UTC)
    assert read(client, CONCEPT, oldest["version"]) == loose
    [merged] = history_of(client, "clients/cobalt-kites/memory/ribbon-bin")
    assert merged["summary"] == "Merge the ribbon note"
    assert history_of(client, "paper-craft/smear")[0]["deleted"]
    assert history_of_error(client, "paper-craft/db/table") and history_of_error(client, "paper-craft/index")

    assert git_import.import_git(store, repo).versions == 0
    commit(repo, {f"concepts/{CONCEPT}.md": loose}, "Loosen again", day="06")
    assert git_import.import_git(store, repo).versions == 1
    assert history_of(client, CONCEPT)[0]["summary"] == "Loosen again"

    export.export(store, tmp_path / "out")
    assert (tmp_path / "out/concepts/guide.md").read_text() == concept("Guide", "Start here.")
    assert not (tmp_path / "out/concepts/paper-craft/smear.md").exists()

    (tmp_path / "plain").mkdir()
    with pytest.raises(ValueError):
        git_import.import_git(store, tmp_path / "plain")


def test_an_imported_card_whose_header_holds_an_impossible_date_stops_nothing(hive, tmp_path):
    """Git can hold a card that Hive would refuse. The history of the card and the change that
    repairs it failed on a date such as 30 February."""
    client, _, store, _ = hive
    repo = tmp_path / "corpus"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    broken = concept("Folding", "Fold within two units.", extra="since: 2026-02-30\n")
    commit(repo, {f"concepts/{CONCEPT}.md": broken}, "Add a card", day="01")
    git_import.import_git(store, repo)

    [version] = history_of(client, CONCEPT)
    assert version["title"] is None
    refused = propose_change(client, [{"card_id": CONCEPT, "retire": True}])
    assert "its header cannot be read; give its new content instead" in refused["error"]
    repaired = propose_change(client, [{"card_id": CONCEPT, "content": concept(
        "Folding", "Fold once.", status="retired", extra="until: '2026-04-01'\n")}])
    [edit] = open_card(client, repaired["id"])["card_content_change"]["edits"]
    assert edit["change"] == "retired"


def test_the_app_serves_the_export_as_soon_as_it_starts(hive, settings, tmp_path):
    store = hive[2]
    repo = tmp_path / "corpus"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    commit(repo, {"concepts/guide.md": concept("Guide", "Start here.")}, "Add a guide", day="01")
    git_import.import_git(store, repo)
    served = tmp_path / "served"
    settings = settings.model_copy(update={"publication_export": served, "concepts_dir": served / "concepts"})
    with TestClient(build_http_app(settings), base_url=settings.public_origin):
        assert (served / "concepts/guide.md").read_text() == concept("Guide", "Start here.")


def test_import_adds_only_what_differs_from_a_publication_hive_made(hive, tmp_path):
    client, database, store, outbox = hive
    repo = tmp_path / "corpus"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    older = concept("Folding", "Fold within three units.")
    commit(repo, {f"concepts/{CONCEPT}.md": older}, "Start", day="01")

    def published(text):
        change = publish_change(client, database, store, outbox,
                                [{"card_id": CONCEPT, "content": concept("Folding", text)}])
        [job] = [job for job in outbox.iterdir() if job.name.endswith(change)]
        return job.name, (job / f"concepts/{CONCEPT}.md").read_text()

    job, written = published("Fold within two units.")
    git(repo, "switch", "-q", "-c", f"hive-review/{job}")
    commit(repo, {f"concepts/{CONCEPT}.md": written}, f"Hive review {job}", day="02")
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", f"hive-review/{job}", "-m",
        f"Merge pull request #4 from sample/hive-review/{job}", day="03")
    # Only the older card is new, and versions are numbered by when they were published.
    assert git_import.import_git(store, repo).versions == 1
    assert [row["version"] for row in history_of(client, CONCEPT)] == [2, 1]
    assert read(client, CONCEPT, 1) == older
    assert "two units" in read(client, CONCEPT, 2)

    # A later commit stays current although it is dated before Hive recorded its publication.
    reworded = written.replace("two units", "two small units")
    commit(repo, {f"concepts/{CONCEPT}.md": reworded}, "Reword by hand", day="04")
    assert git_import.import_git(store, repo).versions == 1
    assert read(client, CONCEPT, history_of(client, CONCEPT)[0]["version"]) == reworded

    # Someone edits Hive's next pull request, then squashes it.
    job, written = published("Fold within one unit.")
    edited = written.replace("one unit", "half a unit")
    commit(repo, {f"concepts/{CONCEPT}.md": edited}, f"Hive review {job} (#5)", day="05")
    assert git_import.import_git(store, repo).versions == 1
    assert read(client, CONCEPT, history_of(client, CONCEPT)[0]["version"]) == edited


def test_an_import_keeps_a_card_deletion_that_follows_hives_own_commit(hive, tmp_path):
    """A card Git deleted, Hive published again and Git deleted again stays deleted."""
    client, database, store, outbox = hive
    change = publish_change(client, database, store, outbox,
                            [{"card_id": CONCEPT, "content": concept("Folding", "Fold within two units.")}])
    [job] = [job for job in outbox.iterdir() if job.name.endswith(change)]
    name = f"concepts/{CONCEPT}.md"
    written = (job / name).read_text()

    repo = tmp_path / "corpus"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    commit(repo, {name: concept("Folding", "Fold by eye.")}, "Add the card by hand", day="01")
    commit(repo, {name: None}, "Take it out", day="02")
    commit(repo, {name: written}, f"Hive review {job.name}", day="03")
    commit(repo, {name: None}, "Take it out again", day="04")
    git_import.import_git(store, repo)
    assert history_of(client, CONCEPT)[0]["deleted"]


def test_cards_published_before_history_existed_get_their_first_version(hive, settings):
    client, database, store, outbox = hive
    note = file(client, "Put the practice ribbon in the blue bin.")
    approve(client, note)
    publish_all(database, store, outbox)
    with psycopg.connect(database[0]) as owner:
        owner.execute("DELETE FROM hive_app.card_versions")
        role = database[1].split("user=")[1].split()[0]
    initialize(database[0], role)
    initialize(database[0], role)
    [version] = history_of(client, f"clients/cobalt-kites/memory/note-{note}")
    assert [a["name"] for a in version["approvals"]] == ["Ribbon Reviewer"]
    assert "blue bin" in read(client, f"clients/cobalt-kites/memory/note-{note}", version["version"])


def test_an_import_keeps_a_card_replaced_before_history_existed_replaced(hive, settings, tmp_path):
    client, database, store, outbox = hive
    old = file(client, "Put the practice ribbon in the blue bin.")
    approve(client, old)
    publish_all(database, store, outbox)
    card_id = f"clients/cobalt-kites/memory/note-{old}"
    new = file(client, "Put the practice ribbon in the green bin.")
    assert "decision_id" in decide(client, new, open_card(client, new), action="approve_and_replace",
                                   replaces=old)
    publish_all(database, store, outbox)
    with psycopg.connect(database[0]) as owner:
        owner.execute("DELETE FROM hive_app.card_versions")
        role = database[1].split("user=")[1].split()[0]
    initialize(database[0], role)

    repo = tmp_path / "corpus"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    [job] = [job for job in outbox.iterdir() if job.name.endswith(old)]
    # Git holds only the first publication, as someone edited it before merging.
    edited = (job / f"{card_id}.md").read_text().replace("blue bin", "blue tin")
    commit(repo, {f"{card_id}.md": edited}, f"Hive review {job.name}", day="01")
    assert git_import.import_git(store, repo).versions == 1
    assert "status: superseded" in read(client, card_id, history_of(client, card_id)[0]["version"])
    assert "blue tin" in read(client, card_id, 2)


def test_web_pages_show_history_and_differences_to_members_only(connector, database, settings, tmp_path):
    client, provider = connector
    store = Store(database[1], settings.admin_group)
    for text in ("Use the blue bin.", "Use the green bin."):
        publish_change(client, database, store, tmp_path,
                       [{"card_id": MEMORY, "content": memory("Ribbon bin", text)}])
    newest, oldest = history_of(client, MEMORY)
    provider.sign_in(client, ["sample-kites"])
    page = unescape(client.get("/knowledge/card/history", params={"id": MEMORY}).text)
    assert "Ribbon Reviewer (level 1," in page and f"Version {oldest['version']}" in page
    # An approval's day and time read as a publication's do.
    decided = datetime.fromisoformat(newest["approvals"][0]["decided_at"])
    assert f"{decided:%d %b %Y, %H:%M} UTC</time>)" in page
    compare = client.get("/projects/cobalt-kites/knowledge/card/compare",
                         params={"id": MEMORY, "from": oldest["version"], "to": newest["version"]})
    assert '<span class="removed">-Use the blue bin.' in compare.text
    assert '<span class="added">+Use the green bin.' in compare.text
    # The reader sees the lines, not the markers that place them in a file.
    assert "@@" not in compare.text

    # This app serves no corpus, so a link to the card leads to its versions.
    publish_change(client, database, store, tmp_path, [{"card_id": CONCEPT, "content": concept("Folding", "Fold.")}])
    publish_change(client, database, store, tmp_path, [{"card_id": CONCEPT, "retire": True}])
    gone = client.get("/knowledge/card", params={"id": CONCEPT})
    assert (gone.status_code, gone.headers["location"].split("?")[0]) == (303, "/knowledge/card/history")
    assert "Search does not return this card now." in client.get(gone.headers["location"]).text
    assert client.get("/knowledge/card", params={"id": "paper-craft/never-filed"}).status_code == 404

    client.cookies.clear()
    provider.sign_in(client, ["sample-robots"])
    assert client.get("/knowledge/card/history", params={"id": MEMORY}).status_code == 404
    assert client.get("/knowledge/card/compare",
                      params={"id": MEMORY, "from": oldest["version"], "to": newest["version"]}).status_code == 404
    assert "error" in tool(client, "card_history", {"card_id": MEMORY}, groups=("sample-robots",))


def test_a_folder_of_edited_cards_is_filed_as_one_change(hive, settings, tmp_path):
    client, database, store, outbox = hive
    publish_change(client, database, store, outbox,
                   [{"card_id": CONCEPT, "content": concept("Folding", "Fold within one unit.")},
                    {"card_id": "paper-craft/glue", "content": concept("Glue", "Wipe early.")}])
    folder = tmp_path / "edited"
    export.export(store, folder)
    (folder / "concepts/paper-craft/glue.md").write_text(concept("Glue", "Wipe at once."))
    # An export holds every project's cards; this person may not see that project's history.
    (folder / "clients/plum-robots/memory").mkdir(parents=True)
    (folder / "clients/plum-robots/memory/arm.md").write_text(memory("Arm", "Invented."))
    store.see_proxy_person(MEMBER)
    card_id, count = propose(store, settings, Namespace(
        folder=folder, project="cobalt-kites", title="Glue", reason="Invented.",
        submitted_by=MEMBER.subject))
    assert count == 1
    [edit] = open_card(client, card_id)["card_content_change"]["edits"]
    assert edit["card_id"] == "paper-craft/glue"
    export.export(store, tmp_path / "clean")
    with pytest.raises(ValueError, match="reads the same"):
        changes.differing(store, MEMBER, "cobalt-kites", tmp_path / "clean")


def export_app(settings, served, monkeypatch, **update):
    """A second app over the same database, publishing to an export folder."""
    settings = settings.model_copy(update={"publication_export": served, **update})
    provider = Provider(settings, monkeypatch)
    return TestClient(build_http_app(settings), base_url=settings.public_origin, follow_redirects=False), provider


def test_history_pages_link_a_card_page_and_say_when_search_leaves_the_card_out(hive, settings, tmp_path, monkeypatch):
    client, database, store, outbox = hive
    for text in ("Use the blue bin.", "Use the green bin."):
        publish_change(client, database, store, outbox,
                       [{"card_id": MEMORY, "content": memory("Ribbon bin", text)}])
    publish_change(client, database, store, outbox, [{"card_id": CONCEPT, "content": concept("Folding", "Fold.")}])
    publish_change(client, database, store, outbox, [{"card_id": CONCEPT, "retire": True}])
    repo = tmp_path / "corpus"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    for day, text in (("01", concept("Smear", "Wipe.")), ("02", concept("Smear", "Wipe early.")), ("03", None)):
        commit(repo, {"concepts/paper-craft/smear.md": text}, "Change the smear card", day=day)
    git_import.import_git(store, repo)
    served = tmp_path / "served"
    web, provider = export_app(settings, served, monkeypatch, concepts_dir=str(served / "concepts"),
                               clients_dir=str(served / "clients"))
    with web:
        provider.sign_in(web, ["sample-kites"])
        card_page = 'href="/projects/cobalt-kites/knowledge/card?id=clients/cobalt-kites/memory/ribbon-bin"'
        for path, extra in (("history", {}), ("compare", {"from": 1, "to": 2})):
            # The workspace route: the card has its page in its own project.
            page = web.get(f"/knowledge/card/{path}", params={"id": MEMORY, **extra}).text
            assert card_page in page and "Search does not return" not in page, path
            page = web.get(f"/knowledge/card/{path}", params={"id": CONCEPT, **extra}).text
            assert f'href="/knowledge/card?id={CONCEPT}"' in page, path
            page = web.get(f"/knowledge/card/{path}", params={"id": "paper-craft/smear", **extra}).text
            assert ">Card</a>" not in page, path
        for ended in (CONCEPT, "paper-craft/smear"):
            page = web.get("/knowledge/card/history", params={"id": ended}).text
            assert "Search does not return this card now." in page, ended


def test_a_reviewer_of_an_export_only_app_sees_a_dangling_link(hive, settings, tmp_path, monkeypatch):
    client = hive[0]
    change = propose_change(client, [{"card_id": MEMORY, "content": memory(
        "Ribbon bin", "Use the blue bin.", extra="since: 2025-01-01\nrelated: [paper-craft/nowhere]\n")}])["id"]
    web, _ = export_app(settings, tmp_path / "served", monkeypatch,
                        connector_proxy_secret=type(settings.session_secret)(PROXY_SECRET))
    with web:
        assert open_card(web, change)["card_content_corpus_checks"]["errors"] == [
            f"{MEMORY}: dangling link target 'paper-craft/nowhere'"]


def repository(files):
    """GitHub's REST paths that publication uses, over an invented repository."""
    writes = []

    def answer(request):
        path = request.url.path.removeprefix("/repos/sample/corpus")
        if request.method == "GET" and path == "/pulls":
            return httpx.Response(200, json=[])
        if request.method == "GET" and path == "":
            return httpx.Response(200, json={"default_branch": "main"})
        if path.startswith("/git/ref/heads/hive-review"):
            return httpx.Response(404, json={})
        if path == "/git/ref/heads/main":
            return httpx.Response(200, json={"object": {"sha": "head"}})
        if path == "/git/commits/head":
            return httpx.Response(200, json={"tree": {"sha": "tree"}})
        if path.startswith("/contents/"):
            name = path.removeprefix("/contents/")
            if name not in files:
                return httpx.Response(404, json={})
            return httpx.Response(200, json={"content": base64.encodebytes(files[name].encode()).decode()})
        writes.append((path, json.loads(request.content)))
        return httpx.Response(201, json={"sha": "made"})

    client = httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(answer))
    return GitHub("sample/corpus", "invented-token", client=client), writes


def test_a_github_change_never_overwrites_an_edit_hive_has_not_seen():
    files = {"concepts/paper-craft/glue.md": "new text\n", "concepts/paper-craft/fresh.md": "fresh\n"}
    expected = {"concepts/paper-craft/glue.md": "reviewed text\n", "concepts/paper-craft/fresh.md": None}
    publisher, writes = repository({"concepts/paper-craft/glue.md": "edited in the repository\n"})
    assert publisher.publish("job", files, expected) == "differs"
    assert writes == []
    publisher, writes = repository({"concepts/paper-craft/glue.md": "reviewed text\n"})
    assert publisher.publish("job", files, expected) == "pending"
    assert [path for path, _ in writes] == ["/git/trees", "/git/commits", "/git/refs", "/pulls"]
    assert {entry["path"]: entry["content"] for entry in writes[0][1]["tree"]} == files
