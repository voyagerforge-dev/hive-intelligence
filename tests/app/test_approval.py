import json
from pathlib import Path

import psycopg
import pytest

from hive.app.cards import parse_draft
from hive.app.db import Identity, Store
from tests.app.test_shell import csrf_from

pytest_plugins = ["tests.app.test_shell"]


def test_approval_settings_snapshot_and_one_person_one_level(browser, provider, database, settings):
    provider.sign_in(browser, ["sample-admins"])
    page = browser.get("/settings")
    assert "Approval route" in page.text
    csrf = csrf_from(page)
    assert browser.post("/settings/projects", data={"csrf": csrf, "slug": "cobalt-kites",
                        "name": "Cobalt Kites", "hive_name": "Paper Insects",
                        "sign_in_group": "sample-kites"}).status_code == 303
    role_path = "/settings/approval/roles"
    route_path = "/settings/approval/route"
    assert browser.post(role_path, data={"csrf": "wrong", "name": "Lead",
                                        "sign_in_group": "sample-leads"}).status_code == 403
    for role, group in (("Lead", "sample-leads"), ("Manager", "sample-managers")):
        assert browser.post(role_path, data={"csrf": csrf, "name": role,
                                            "sign_in_group": group}).status_code == 303
    for blank in ({"name": "Lead", "sign_in_group": "   "}, {"name": "   ", "sign_in_group": "sample-leads"}):
        assert browser.post(role_path, data={"csrf": csrf, **blank}).status_code == 422
    assert browser.post(route_path, data={"csrf": csrf, "level_1": "Unknown"}).status_code == 422
    assert browser.post(route_path, data={"csrf": csrf, "level_2": "Lead"}).status_code == 422
    assert browser.post(route_path, data={"csrf": csrf, "level_1": "Lead", "level_2": "Manager"}).status_code == 303

    store = Store(database[1], settings.admin_group)
    contributor = Identity("fictional-person", ("sample-kites",))
    examples = json.loads(Path(__file__).with_name("fixtures").joinpath("draft_conversations.json").read_text())
    draft = parse_draft(examples[0]["card"], subject=contributor.subject)
    first = store.file_draft(contributor, draft, examples[0]["words"])

    assert browser.post(role_path, data={"csrf": csrf, "name": "Lead",
                                        "sign_in_group": "new-leads"}).status_code == 303
    assert browser.post(route_path, data={"csrf": csrf, "project": "cobalt-kites", "level_1": "Manager",
                        "level_2": "Lead", "level_3": "Manager", "level_4": "Administrator"}).status_code == 303
    second = store.file_draft(contributor, draft, examples[0]["words"])
    assert browser.post(route_path, data={"csrf": csrf, "project": "cobalt-kites"}).status_code == 303
    third = store.file_draft(contributor, draft, examples[0]["words"])
    assert store.note(contributor, first)["approval_route"] == [
        {"name": "Lead", "sign_in_group": "new-leads"},
        {"name": "Manager", "sign_in_group": "sample-managers"},
    ]
    assert [r["name"] for r in store.note(contributor, second)["approval_route"]] == [
        "Manager", "Lead", "Manager", "Administrator",
    ]
    assert store.note(contributor, third)["approval_route"][0]["sign_in_group"] == "new-leads"
    assert store.note(contributor, second)["approval_route"][3] == {
        "name": "Administrator", "sign_in_group": settings.admin_group}
    renamed = Store(database[1], "renamed-admins")
    assert renamed.note(contributor, second)["approval_route"][3]["sign_in_group"] == "renamed-admins"
    assert store.note(Identity("other-person", ("sample-robots",)), first) is None

    insert = """INSERT INTO hive_app.approval_decisions
        (project_slug, card_id, level, subject, display_name, action)
        VALUES ('cobalt-kites', %s, %s, %s, 'Fictional Reviewer', 'approve')"""
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute(insert, (first, 1, "reviewer-a"))
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute(insert, (first, 2, "reviewer-a"))
        conn.execute(insert, (first, 2, "reviewer-b"))
    assert [d["level"] for d in store.note(contributor, first)["approval_trail"]] == [1, 2]
    browser.cookies.clear()
    provider.sign_in(browser, ["sample-kites"])
    assert browser.post(route_path, data={"csrf": csrf, "level_1": "Lead"}).status_code == 404
    assert "Fictional Reviewer" in browser.get(f"/memos/{first}").text
