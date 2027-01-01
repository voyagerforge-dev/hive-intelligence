import json

import httpx
import psycopg
import pytest
import yaml

from hive.app import publication
from hive.app.db import Identity, Store
from hive.app.publication import Outbox, ReviewWorker, corpus_id, corpus_path
from tests.app.test_notes import mcp_request, tool

pytest_plugins = ["tests.app.test_notes"]
REVIEWER = {"groups": ("sample-kites", "sample-admins", "sample-leads"), "subject": "ribbon-reviewer",
            "extra": {"X-Hive-Author": "Ribbon Reviewer", "X-Hive-Platform": "Kite Assistant"}}
ANOTHER = {**REVIEWER, "subject": "second-reviewer"}


def file(client, statement, *, title="Invented ribbon procedure", project="cobalt-kites", kind="memory", extra="", **caller):
    card = f"""---
type: {kind}
title: {json.dumps(title)}
description: An invented observation.
client: {project}
tags: [ribbons]
since: 2025-01-01
{extra}---

{statement}
"""
    return tool(client, "submit_card", {"card": card, "original_words": "Unpublished original words"}, **caller)["id"]


def open_card(client, card_id, reviewer=REVIEWER):
    return tool(client, "get_review_card", {"card_id": card_id}, **reviewer)


def decide(client, identifier, card, *, action="approve", reviewer=REVIEWER, **options):
    return tool(client, "decide", {"card_id": identifier, "version": card["version"], "action": action, **options},
                **reviewer)


def elapsed(database):
    with psycopg.connect(database[0]) as admin:
        admin.execute("UPDATE hive_app.approval_decisions SET take_effect_at=now()-interval '1 second' WHERE status='held'")


def test_levels_tokens_timing_and_publication(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    admin = Identity("review-setup", (settings.admin_group,))
    store.save_role(admin, "Ribbon lead", "sample-leads")
    store.save_approval_route(admin, "", ["Administrator", "Ribbon lead"])
    first = file(client, "Put the practice ribbon in the blue bin.")
    private = file(client, "Unseen project statement", project="plum-robots", groups=("sample-robots",))
    assert "error" in open_card(client, private)
    assert "error" in open_card(client, first, {"subject": "non-reviewer"})
    assert tool(client, "my_review_tasks")["waiting"] == 0

    summary = tool(client, "my_review_tasks", **REVIEWER)
    assert summary["waiting"] == 1
    serialized = json.dumps(summary)
    for forbidden in ("Invented ribbon procedure", "cobalt-kites", first, "version", "ribbon-reviewer"):
        assert forbidden not in serialized
    listing = tool(client, "list_review_tasks", **REVIEWER)
    assert listing["groups"][0]["tasks"][0]["card_id"] == first
    with psycopg.connect(database[0]) as db:
        assert db.execute("SELECT last_pull_platform FROM hive_app.seen_people WHERE subject=%s",
                          (REVIEWER["subject"],)).fetchone() == ("Kite Assistant",)
    card = open_card(client, first)
    assert "Unpublished original words" not in json.dumps(card)
    assert "error" in decide(client, first, card, reviewer=ANOTHER)
    hold = decide(client, first, card)
    assert hold["confirmation"] == "enforced rules"
    assert tool(client, "my_review_tasks", **REVIEWER)["decided_under_your_name_24h"]["undo_open"] == 1
    worker = ReviewWorker(store, Outbox(tmp_path))
    worker.tick()
    assert not list(tmp_path.iterdir())
    elapsed(database)
    worker.tick()
    assert not list(tmp_path.iterdir())
    assert "error" in open_card(client, first)
    assert tool(client, "my_review_tasks", **REVIEWER)["waiting"] == 0
    level2 = open_card(client, first, ANOTHER)
    assert level2["level"] == 2
    assert level2["approval_trail"][0]["display_name"] == "Ribbon Reviewer"
    assert "error" in decide(client, first, card, reviewer=ANOTHER)
    assert "decision_id" in decide(client, first, level2, reviewer=ANOTHER)
    elapsed(database)
    worker.tick()
    [published] = tmp_path.glob(f"*/clients/cobalt-kites/memory/note-{first}.md")
    header = yaml.safe_load(published.read_text().split("---", 2)[1])
    assert (header["type"], header["client"], header["status"]) == ("memory", "cobalt-kites", "approved")
    assert "Put the practice ribbon" in published.read_text()
    assert tool(client, "get_project_state", {"project": "cobalt-kites"})["current"][0]["card"].endswith(
        "Put the practice ribbon in the blue bin.\n")
    with psycopg.connect(database[0]) as db:
        assert db.execute("SELECT count(*) FROM hive_app.approval_decisions WHERE opened_at IS NOT NULL").fetchone() == (2,)
    store.save_approval_route(admin, "", ["Administrator"])


def test_conflict_details_clarification_and_publish_failure(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    first = file(client, "Store the sample in the yellow bin.", subject="first-voice")
    assert "decision_id" in decide(client, first, open_card(client, first))
    elapsed(database)
    worker = ReviewWorker(store, Outbox(tmp_path))
    worker.tick()
    target = f"clients/cobalt-kites/memory/note-{first}"
    second = file(client, "Store the sample in the green bin.", extra=f"supersedes: [{first}]\n",
                  subject="second-voice")
    card = open_card(client, second)
    assert len(card["card_content_statements"]) == 2
    assert {p["submitter_id"] for p in card["submitters"]} == {"first-voice", "second-voice"}
    request = {"card_id": second, "version": card["version"], "asked": ["first-voice", "second-voice"]}
    assert "error" in tool(client, "record_clarification", {**request, "asked": ["someone else"]}, **REVIEWER)
    assert tool(client, "record_clarification", request, **REVIEWER)["state"] == "Waiting for clarification"
    assert "error" in decide(client, second, card)
    listed = tool(client, "my_review_tasks", **REVIEWER)
    assert listed["waiting_for_clarification"]["count"] == 1

    class Reject:
        def publish(self, job, changes):
            assert len(changes) == 2
            assert "status: superseded" in changes[target + ".md"]
            return "failed"

    card = open_card(client, second)
    assert decide(client, second, card, action="approve_and_replace", replaces=first)["decision_id"]
    elapsed(database)
    ReviewWorker(store, Reject()).tick()
    assert "rejected" in open_card(client, second)["publication_error"]
    assert decide(client, second, open_card(client, second), action="decline", reason="not_correct")["decision_id"]
    elapsed(database)
    worker.tick()
    own = tool(client, "list_my_cards", subject="second-voice")["cards"][0]
    assert (own["status"], own["decline_reason"]) == ("declined", "not_correct")


def test_batch_undo_privacy_and_blind_reads(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    duo = [file(client, "The test spool is aluminum.", title=f"Spool report {n}") for n in (1, 2)]
    decisions = [{"card_id": i, "version": open_card(client, i)["version"], "action": "approve"} for i in duo]
    assert "error" in tool(client, "decide_batch", {"decisions": decisions}, **REVIEWER)
    decisions[1].update(action="decline", reason="already_known")
    batch = tool(client, "decide_batch", {"decisions": decisions}, **REVIEWER)
    assert "error" in tool(client, "undo_decision", {"decision_id": batch["decision_id"]}, **ANOTHER)
    assert tool(client, "undo_decision", {"decision_id": batch["decision_id"]}, **REVIEWER)["count"] == 2
    assert "error" in tool(client, "decide_batch", {"decisions": decisions}, **REVIEWER)
    elapsed(database)
    ReviewWorker(store, Outbox(tmp_path)).tick()
    assert not list(tmp_path.iterdir())

    blocked = file(client, "Use the synthetic address team@example.invalid for this practice.")
    card = open_card(client, blocked)
    assert card["rule_checks"][0]["kind"] == "private_data"
    assert "error" in decide(client, blocked, card)
    held = decide(client, blocked, card, action="change", wrong_findings=["private_data"])
    assert "decision_id" in held
    assert open_card(client, blocked, ANOTHER).get("error")
    assert tool(client, "undo_decision", {"decision_id": held["decision_id"]}, **REVIEWER)["count"] == 1
    elapsed(database)
    ReviewWorker(store, Outbox(tmp_path)).tick()
    assert open_card(client, blocked)["rule_checks"][0]["kind"] == "private_data"
    card = open_card(client, blocked)
    held = decide(client, blocked, card, action="change", wrong_findings=["private_data"])
    assert open_card(client, blocked).get("error")
    ReviewWorker(store, Outbox(tmp_path)).tick()
    assert open_card(client, blocked).get("error")
    elapsed(database)
    ReviewWorker(store, Outbox(tmp_path)).tick()
    assert not open_card(client, blocked)["rule_checks"]
    with psycopg.connect(database[0]) as db:
        assert db.execute("""SELECT subject,status,decided_at IS NOT NULL,defaults->'cleared_findings'->>0 LIKE 'private_data:%%'
                             FROM hive_app.approval_decisions WHERE decision_id=%s""",
                          (held["decision_id"],)).fetchone() == (REVIEWER["subject"], "changed", True, True)
        db.execute("UPDATE hive_app.cards SET body=replace(body,'team@example.invalid','other@example.invalid') WHERE id=%s",
                   (blocked,))
    edited = open_card(client, blocked)
    assert edited["rule_checks"][0]["kind"] == "private_data"
    assert "error" in decide(client, blocked, edited)

    blind = file(client, "Only the statement is public to the reviewer.")
    audit = file(client, "The audit statement stands alone.")
    with psycopg.connect(database[0]) as db:
        for kind, identifier in (("random_check", blind), ("audit", audit)):
            db.execute("UPDATE hive_app.cards SET blind_kind = %s, checker_output = %s::jsonb WHERE id = %s",
                       (kind, '{"type":"sample hidden answer","verdict":"sample hidden verdict","findings":["sample hidden finding"]}',
                        identifier))
    for identifier in (blind, audit):
        card = open_card(client, identifier)
        assert "sample hidden" not in json.dumps(card)
        assert "type:" not in card["card_content"] and "type" not in card["defaults"]
        assert "rule_checks" not in card and "Blind check" in card["marks"]
    assert "error" in decide(client, audit, open_card(client, audit))
    blind_card = open_card(client, blind)
    assert "error" in tool(client, "decide_batch", {"decisions": [{"card_id": blind, "action": "approve",
                             "version": blind_card["version"]}]}, **REVIEWER)
    assert "decision_id" in decide(client, blind, blind_card)
    with psycopg.connect(database[0]) as db:
        assert db.execute("SELECT blind FROM hive_app.approval_decisions WHERE card_id=%s", (blind,)).fetchone() == (True,)


def test_move_to_shared_requires_human_level_one(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    reviewer = {**REVIEWER, "groups": (*REVIEWER["groups"], "sample-robots")}
    identifier = file(client, "All sample spools use a blue label.", title="Sample Spools (Blue Label)",
                      extra="product: demo-supplies\n")
    card = open_card(client, identifier, reviewer)
    held = decide(client, identifier, card, reviewer=reviewer, type="concept", project="plum-robots")
    assert "decision_id" in held, held
    elapsed(database)
    ReviewWorker(store, Outbox(tmp_path)).tick()
    [shared] = tmp_path.glob(f"*/concepts/demo-supplies/sample-spools-blue-label-{identifier}.md")
    header = yaml.safe_load(shared.read_text().split("---", 2)[1])
    assert (header["type"], header["product"]) == ("concept", "demo-supplies")
    assert "client" not in header
    with psycopg.connect(database[0]) as db:
        assert db.execute("SELECT project_slug,level FROM hive_app.approval_decisions WHERE card_id=%s",
                          (identifier,)).fetchone() == ("plum-robots", 1)
        assert db.execute("SELECT project_slug FROM hive_app.card_words WHERE card_id=%s",
                          (identifier,)).fetchone() == ("plum-robots",)


def publish_all(database, store, outbox):
    elapsed(database)
    ReviewWorker(store, Outbox(outbox)).tick()


def statuses(job):
    return sorted((yaml.safe_load(f.read_text().split("---", 2)[1])["status"], f.name)
                  for f in job.glob("concepts/demo-supplies/*.md"))


def test_shared_correction_publishes_under_product(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    identifier = file(client, "Sample spools use a white label instead.", kind="correction",
                      title="Sample Spools: Revised Label",
                      extra="product: demo-supplies\nrelated: [demo-supplies/sample-spools-blue-label]\n")
    assert "decision_id" in decide(client, identifier, open_card(client, identifier))
    publish_all(database, store, tmp_path)
    [shared] = tmp_path.glob(f"*/concepts/demo-supplies/corrections/sample-spools-revised-label-{identifier}.md")
    header = yaml.safe_load(shared.read_text().split("---", 2)[1])
    assert (header["type"], header["product"]) == ("correction", "demo-supplies")
    assert header["corrects"] == "demo-supplies/sample-spools-blue-label"
    assert "client" not in header


def test_shared_cards_with_one_title_publish_to_separate_files(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    ids = [file(client, f"Sample spools use label {n}.", kind="correction", title="Sample Spools",
                extra="product: demo-supplies\nrelated: [demo-supplies/spools]\n") for n in ("one", "two")]
    for identifier in ids:
        assert "decision_id" in decide(client, identifier, open_card(client, identifier))
    publish_all(database, store, tmp_path)
    published = sorted(f.name for f in tmp_path.glob("*/concepts/demo-supplies/corrections/*.md"))
    assert published == sorted(f"sample-spools-{identifier}.md" for identifier in ids)


def test_same_title_replacement_keeps_both_cards(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    first = file(client, "All sample spools use a blue label.", kind="concept", title="Sample Spools",
                 extra="product: demo-supplies\n")
    assert "decision_id" in decide(client, first, open_card(client, first))
    publish_all(database, store, tmp_path)
    second = file(client, "All sample spools use a white label.", kind="concept", title="Sample Spools",
                  extra="product: demo-supplies\n")
    assert "decision_id" in decide(client, second, open_card(client, second), action="approve_and_replace",
                                   replaces=first)
    publish_all(database, store, tmp_path)
    [job] = [d for d in tmp_path.iterdir() if (d / "concepts").is_dir() and d.name.endswith(second)]
    assert statuses(job) == [("approved", f"sample-spools-{second}.md"),
                             ("superseded", f"sample-spools-{first}.md")]


@pytest.mark.parametrize("product_field", ["", "product: '../demo-supplies'\n", "product: clients\n"])
def test_shared_card_without_valid_product_is_blocked_until_a_reviewer_sets_one(
        connector, database, settings, tmp_path, product_field):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    identifier = file(client, "Store the test labels flat.", kind="concept", extra=product_field)
    card = open_card(client, identifier)
    assert [c["kind"] for c in card["rule_checks"]] == ["product"]
    assert "Set a product" in card["rule_checks"][0]["description"]
    assert "error" in decide(client, identifier, card)
    assert "decision_id" in decide(client, identifier, card, action="change", product="demo-supplies")
    elapsed(database)
    ReviewWorker(store, Outbox(tmp_path)).tick()
    card = open_card(client, identifier)
    assert card["rule_checks"] == []
    assert "decision_id" in decide(client, identifier, card)
    publish_all(database, store, tmp_path)
    [shared] = tmp_path.glob("*/concepts/demo-supplies/*.md")
    assert yaml.safe_load(shared.read_text().split("---", 2)[1])["product"] == "demo-supplies"


def test_setting_a_product_keeps_a_private_data_clearance(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    identifier = file(client, "Write to demo-person@example.invalid about the sample spools.", kind="concept")
    card = open_card(client, identifier)
    assert sorted(c["kind"] for c in card["rule_checks"]) == ["private_data", "product"]
    assert "decision_id" in decide(client, identifier, card, action="change",
                                   wrong_findings=["private_data"], product="demo-supplies")
    publish_all(database, store, tmp_path)
    assert open_card(client, identifier)["rule_checks"] == []


def test_product_default_is_a_slug(connector):
    client, _ = connector
    identifier = file(client, "Store the test labels flat.", kind="concept", extra="product: demo-supplies\n")
    card = open_card(client, identifier)
    arguments = {"card_id": identifier, "version": card["version"], "action": "change", "product": "Demo Supplies"}
    assert mcp_request(client, "tools/call", {"name": "decide", "arguments": arguments},
                       **REVIEWER).json()["result"]["isError"]


def test_destructive_annotations(connector):
    client, _ = connector
    tools = {t["name"]: t["annotations"] for t in mcp_request(client, "tools/list").json()["result"]["tools"]}
    assert {name for name, a in tools.items() if a["destructiveHint"]} == {"decide", "decide_batch"}


def test_identical_statements_publish_once(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    twins = [file(client, "Coil the demo ribbon clockwise.", title=f"Coil note {n}", subject=f"twin-{n}") for n in (1, 2)]
    for identifier in twins:
        assert "decision_id" in decide(client, identifier, open_card(client, identifier))
    elapsed(database)
    ReviewWorker(store, Outbox(tmp_path)).tick()
    assert len(list(tmp_path.glob("*/clients/cobalt-kites/memory/*.md"))) == 1
    errors = [open_card(client, i).get("publication_error") for i in twins]
    assert sorted(bool(e) for e in errors) == [False, True]
    assert "exactly this statement" in next(e for e in errors if e)


def test_publication_in_flight_is_not_overtaken_and_polls_back_off(connector, database, settings, tmp_path, monkeypatch):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    low, high = sorted(file(client, "Tie the demo knot twice.", title=f"Knot note {n}", subject=f"knot-{n}")
                       for n in (1, 2))

    class Waiting:
        def __init__(self):
            self.jobs: list[str] = []

        def publish(self, job, changes):
            self.jobs.append(job)
            return "pending"

    waiting = Waiting()
    now = [1000.0]
    monkeypatch.setattr(publication, "monotonic", lambda: now[0])
    worker = ReviewWorker(store, waiting)
    assert "decision_id" in decide(client, high, open_card(client, high))
    elapsed(database)
    worker.tick()
    assert len(waiting.jobs) == 1 and waiting.jobs[0].endswith(high)
    assert "decision_id" in decide(client, low, open_card(client, low))
    elapsed(database)
    worker.tick()
    assert len(waiting.jobs) == 1
    now[0] += 31
    worker.tick()
    assert len(waiting.jobs) == 1
    now[0] += 60
    worker.tick()
    assert len(waiting.jobs) == 2 and waiting.jobs[1].endswith(high)
    ReviewWorker(store, Outbox(tmp_path)).tick()
    ReviewWorker(store, Outbox(tmp_path)).tick()
    [published] = tmp_path.glob("*/clients/cobalt-kites/memory/*.md")
    assert published.name == f"note-{high}.md"
    assert "exactly this statement" in open_card(client, low)["publication_error"]


def test_unreachable_corpus_keeps_card_waiting(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    identifier = file(client, "Label the demo reel with green tape.")
    assert "decision_id" in decide(client, identifier, open_card(client, identifier))
    elapsed(database)
    refusal = httpx.HTTPStatusError("refused", request=httpx.Request("GET", "https://corpus.invalid"),
                                    response=httpx.Response(401))

    class Down:
        def __init__(self, error):
            self.error = error

        def publish(self, job, changes):
            raise self.error

    for error in (refusal, OSError("disk full")):
        ReviewWorker(store, Down(error)).tick()
        with psycopg.connect(database[0]) as db:
            assert db.execute("SELECT publication_pending,publication_error FROM hive_app.cards WHERE id=%s",
                              (identifier,)).fetchone() == (True, None)
    ReviewWorker(store, Outbox(tmp_path)).tick()
    assert len(list(tmp_path.glob("*/clients/cobalt-kites/memory/*.md"))) == 1


def test_corpus_errors_back_off_between_attempts(connector, database, settings, monkeypatch):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    identifier = file(client, "Wind the demo spool by hand.")
    assert "decision_id" in decide(client, identifier, open_card(client, identifier))
    elapsed(database)

    class Refusing:
        def __init__(self):
            self.calls = 0

        def publish(self, job, changes):
            self.calls += 1
            raise httpx.ConnectError("unreachable")

    refusing = Refusing()
    now = [5000.0]
    monkeypatch.setattr(publication, "monotonic", lambda: now[0])
    worker = ReviewWorker(store, refusing)
    worker.tick()
    worker.tick()
    assert refusing.calls == 1
    now[0] += 61
    worker.tick()
    assert refusing.calls == 2
    now[0] += 61
    worker.tick()
    assert refusing.calls == 2
    now[0] += 61
    worker.tick()
    assert refusing.calls == 3


def test_blind_card_hides_its_replacement_default(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    first = file(client, "Keep the demo hook on the left rail.")
    assert "decision_id" in decide(client, first, open_card(client, first))
    elapsed(database)
    ReviewWorker(store, Outbox(tmp_path)).tick()
    second = file(client, "Keep the demo hook on the right rail.", extra=f"supersedes: [{first}]\n")
    with psycopg.connect(database[0]) as db:
        db.execute("UPDATE hive_app.cards SET blind_kind='random_check' WHERE id=%s", (second,))
    card = open_card(client, second)
    assert first not in json.dumps(card)
    assert "supersedes" not in card["card_content"]


def test_held_change_applies_after_hold_and_can_be_undone(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    identifier = file(client, "Rinse the demo cup before use.")
    card = open_card(client, identifier)
    assert card["defaults"]["type"] == "memory"
    held = decide(client, identifier, card, action="change", type="issue")
    assert held["takes_effect_at"]
    ReviewWorker(store, Outbox(tmp_path)).tick()
    with psycopg.connect(database[0]) as db:
        assert db.execute("SELECT proposed_type FROM hive_app.cards WHERE id=%s", (identifier,)).fetchone() == ("memory",)
    elapsed(database)
    ReviewWorker(store, Outbox(tmp_path)).tick()
    changed = open_card(client, identifier)
    assert changed["defaults"]["type"] == "issue"
    assert tool(client, "undo_decision", {"decision_id": held["decision_id"]}, **REVIEWER).get("error")


def test_cleared_privacy_finding_survives_the_change_taking_effect(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    card = """---
type: memory
title: "Padded demo title "
description: An invented observation.
client: cobalt-kites
since: 2025-01-01
---

Write to demo-person@example.invalid about the practice ribbon.
"""
    identifier = tool(client, "submit_card", {"card": card, "original_words": "Unpublished original words"})["id"]
    opened = open_card(client, identifier)
    assert opened["rule_checks"][0]["kind"] == "private_data"
    assert "decision_id" in decide(client, identifier, opened, action="change", wrong_findings=["private_data"])
    elapsed(database)
    ReviewWorker(store, Outbox(tmp_path)).tick()
    assert open_card(client, identifier)["rule_checks"] == []


def test_corpus_id_and_path_for_client_cards():
    note_id = "a" * 32
    issue_row = {"id": note_id, "project_slug": "cobalt-kites", "proposed_type": "issue", "published_id": None}
    memory_row = {"id": note_id, "project_slug": "cobalt-kites", "proposed_type": "memory", "published_id": None}

    issue_cid = corpus_id(issue_row)
    assert issue_cid == f"clients/cobalt-kites/issues/note-{note_id}"
    assert corpus_path(issue_cid) == f"clients/cobalt-kites/issues/note-{note_id}.md"

    memory_cid = corpus_id(memory_row)
    assert memory_cid == f"clients/cobalt-kites/memory/note-{note_id}"
    assert corpus_path(memory_cid) == f"clients/cobalt-kites/memory/note-{note_id}.md"

    legacy_row = {**issue_row, "published_id": f"clients/cobalt-kites/issue/note-{note_id}"}
    assert corpus_id(legacy_row) == f"clients/cobalt-kites/issue/note-{note_id}"
    assert corpus_path(corpus_id(legacy_row)) == f"clients/cobalt-kites/issue/note-{note_id}.md"

    with pytest.raises(ValueError, match="Unsupported client card type"):
        corpus_id({**issue_row, "proposed_type": "dbobject"})


def test_issue_card_publishes_under_issues_folder_and_preserves_legacy_target(connector, database, settings, tmp_path):
    client, _ = connector
    store = Store(database[1], settings.admin_group)
    first = file(client, "Tie the ribbon in loops until the replacement bonding kit arrives.",
                 title="Ribbon bonding workaround", kind="issue")
    assert "decision_id" in decide(client, first, open_card(client, first))
    publish_all(database, store, tmp_path)

    [published] = tmp_path.glob(f"*/clients/cobalt-kites/issues/note-{first}.md")
    assert list(tmp_path.glob("*/clients/cobalt-kites/issue/*.md")) == []
    header = yaml.safe_load(published.read_text().split("---", 2)[1])
    assert (header["type"], header["client"], header["status"]) == ("issue", "cobalt-kites", "approved")
    with psycopg.connect(database[0]) as db:
        assert db.execute("SELECT published_id FROM hive_app.cards WHERE id=%s", (first,)).fetchone() == (
            f"clients/cobalt-kites/issues/note-{first}",
        )
        # Simulate an already-published card recorded under the legacy singular path before this fix.
        legacy_id = f"clients/cobalt-kites/issue/note-{first}"
        db.execute("UPDATE hive_app.cards SET published_id=%s WHERE id=%s", (legacy_id, first))

    replacement = file(client, "Install the updated bonding kit and resume standard ribbon clips.",
                       title="Ribbon bonding kit installed", kind="issue",
                       extra=f"supersedes: [{legacy_id}]\n")
    assert "decision_id" in decide(client, replacement, open_card(client, replacement),
                                   action="approve_and_replace", replaces=legacy_id)
    publish_all(database, store, tmp_path)

    [job] = [d for d in tmp_path.iterdir() if d.name.endswith(replacement)]
    new_card = job / f"clients/cobalt-kites/issues/note-{replacement}.md"
    old_card = job / f"{legacy_id}.md"
    assert new_card.is_file() and old_card.is_file()
    new_header = yaml.safe_load(new_card.read_text().split("---", 2)[1])
    old_header = yaml.safe_load(old_card.read_text().split("---", 2)[1])
    assert (new_header["type"], new_header["status"], new_header["supersedes"]) == ("issue", "approved", [legacy_id])
    assert (old_header["type"], old_header["status"]) == ("issue", "superseded")
