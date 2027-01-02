import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from html import unescape
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from hive.app.cards import parse_draft
from hive.app.db import Identity, Store
from hive.app.legacy import LegacyNotes
from hive.app.web import build_http_app
from tests.app.test_shell import Provider

FIXTURES = Path(__file__).parent / "fixtures"
PROXY_SECRET = "local-test-proxy-secret-not-for-use"


def mcp_request(client, method, params=None, *, groups=("sample-kites",), subject="fictional-person",
                secret=PROXY_SECRET, extra=None):
    headers = {"Accept": "application/json, text/event-stream", "X-Hive-Proxy-Secret": secret,
               "X-Hive-Subject": subject, "X-Hive-Groups": json.dumps(groups)}
    return client.post("/mcp", headers=headers | (extra or {}),
                       json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def tool(client, name, arguments=None, **caller):
    reply = mcp_request(client, "tools/call", {"name": name, "arguments": arguments or {}}, **caller)
    assert reply.status_code == 200, reply.text
    output = reply.json()["result"]
    assert not output["isError"], output
    return json.loads(output["content"][0]["text"])


@pytest.fixture
def connector(settings, database, monkeypatch):
    settings = settings.model_copy(update={
        "connector_proxy_secret": type(settings.session_secret)(PROXY_SECRET),
        "legacy_project_slugs": {"cobalt-kites", "plum-robots"},
        "legacy_correction_projects": {"paper-craft": "cobalt-kites"},
    })
    provider = Provider(settings, monkeypatch)
    with psycopg.connect(database[0]) as conn:
        conn.execute("TRUNCATE hive_app.approval_decisions, hive_app.card_words, hive_app.retirement_requests, hive_app.cards, "
                     "hive_app.card_versions, hive_app.course_versions, hive_app.projects, hive_app.hives CASCADE")
    store = Store(database[1])
    for slug, group, name in (("cobalt-kites", "sample-kites", "Cobalt Kites"),
                               ("plum-robots", "sample-robots", "Plum Robots")):
        store.add_project(Identity("fictional-admin", ("sample-admins",)), slug=slug, name=name,
                          hive_name="Paper Insects", sign_in_group=group)
    with TestClient(build_http_app(settings), base_url=settings.public_origin,
                    follow_redirects=False) as client:
        yield client, provider


def test_conversation_drafts_flow_through_mcp_to_notes(connector, database):
    client, provider = connector
    provider.sign_in(client, ["sample-kites"])
    assert mcp_request(client, "tools/list", secret="invalid").status_code == 401
    assert mcp_request(client, "tools/list", extra={"Origin": "https://other.invalid"}).status_code == 403
    assert tool(client, "get_project_state") == {"projects": [{"slug": "cobalt-kites", "name": "Cobalt Kites"}]}
    project = {"project": "cobalt-kites"}
    assert tool(client, "get_project_state", {"project": "plum-robots"}) == {
        "error": "Project not available to this account.",
    }
    with psycopg.connect(database[0]) as conn:
        conn.execute("""INSERT INTO hive_app.cards
            (project_slug, id, title, body, proposed_type, status, topics, decline_reason, submitted_by)
            VALUES ('cobalt-kites', 'clients/cobalt-kites/issues/bonding', 'Ribbon bonding fails', 'Invented',
                    'issue', 'approved', ARRAY['equipment'], NULL, 'fictional-person'),
                   ('cobalt-kites', 'archived', 'Past ribbon holder', 'Invented',
                    'issue', 'retired', ARRAY['past-topic'], NULL, 'fictional-person'),
                   ('cobalt-kites', 'declined-draft', 'Unverified ribbon width', 'Invented',
                    'memory', 'declined', ARRAY['private-topic'], 'Not correct', 'fictional-person')""")
    state = tool(client, "get_project_state", project)
    assert [card["id"] for card in state["current"]] == ["clients/cobalt-kites/issues/bonding"]
    assert state["topics"] == ["equipment"]

    # Worked previews from synthetic conversations, not inferred by a live model in CI.
    drafts = json.loads((FIXTURES / "draft_conversations.json").read_text())
    filed = []
    for case in drafts:
        card = case["card"]
        assert case["words"] in case["conversation"]
        preview = parse_draft(card, subject="fictional-person")
        expected = case["expected"]
        assert preview.proposed_type == expected["proposed_type"]
        assert preview.title == expected["title"]
        if not case["confirmation"]:
            continue
        result = tool(client, "submit_card", {"card": card, "original_words": case["words"]})
        assert result["state"] == "Needs review" and result["status"] == "draft"
        assert result["project"] == "cobalt-kites"
        filed.append(result["id"])
        assert result["url"].endswith(f"/memos/{result['id']}")
        detail = client.get(result["url"])
        assert detail.status_code == 200
        assert card in unescape(detail.text)
        assert case["words"] not in detail.text
        assert expected["title"] in client.get("/projects/cobalt-kites/notes").text
        with psycopg.connect(database[0]) as conn:
            entry = conn.execute("""SELECT proposed_type, title, summary, topics, since::text, related, replaces
                    FROM hive_app.cards WHERE id = %s""", (result["id"],)).fetchone()
            assert entry == tuple(expected.values())
            assert conn.execute("SELECT words FROM hive_app.card_words WHERE card_id = %s",
                                (result["id"],)).fetchone() == (case["words"],)

    assert "DEMO-17" not in client.get("/notes").text
    own = tool(client, "list_my_cards", project)["cards"]
    assert {row["id"] for row in own if row["status"] == "draft"} == set(filed)
    assert next(row for row in own if row["id"] == "declined-draft")["decline_reason"] == "Not correct"
    assert tool(client, "list_my_cards", project, subject="other-person") == {"cards": [], "count": 0}
    assert tool(client, "get_project_state", project)["current"] == state["current"]
    bad_card = drafts[0]["card"].replace("status: draft", "status: approved")
    assert "error" in tool(client, "submit_card", {"card": bad_card, "original_words": "Invented."})
    assert "error" in tool(client, "submit_card", {"card": drafts[0]["card"], "original_words": "Invented."},
                           groups=("sample-robots",))
    client.cookies.clear()
    provider.sign_in(client, ["sample-robots"])
    assert client.get(f"/memos/{filed[0]}").status_code == 404
    assert client.get("/projects/cobalt-kites/notes").status_code == 404
    assert "Spare wind ribbons" not in client.get("/notes").text

    store = Store(database[1])
    member = Identity("fictional-person", ("sample-kites",))
    target = "clients/cobalt-kites/issues/bonding"
    reason = "The invented practice season ended."
    request = store.request_retirement(member, "cobalt-kites", target, reason)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        store.request_retirement(member, "cobalt-kites", filed[0], reason)
    with psycopg.connect(database[0]) as conn:
        assert conn.execute("SELECT card_id, reason FROM hive_app.retirement_requests WHERE id = %s",
                            (request,)).fetchone() == (target, reason)
        assert conn.execute("SELECT status FROM hive_app.cards WHERE id = %s", (target,)
                            ).fetchone() == ("approved",)


def modern_request(client, method, params=None, **caller):
    """A stateless 2026-07-28 request, with the routing headers and `_meta` that revision requires."""
    meta = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientInfo": {"name": "invented-assistant", "version": "1"},
            "io.modelcontextprotocol/clientCapabilities": {}}
    headers = {"MCP-Protocol-Version": "2026-07-28", "Mcp-Method": method}
    if method == "resources/read":
        headers["Mcp-Name"] = params["uri"]
    return mcp_request(client, method, (params or {}) | {"_meta": meta}, extra=headers, **caller)


def test_initialize_serves_the_built_in_skills(connector):
    """Skills over MCP (step 3 of the MCP upgrade plan): contribute, review and author-a-course are served as skills
    whose bytes are the repository's skills/, and every session's instructions still carry the
    filing and review rules for an assistant that cannot load skills."""
    client, _ = connector
    served = mcp_request(client, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "invented-assistant", "version": "1"}}).json()["result"]["instructions"]
    assert "skill://contribute/SKILL.md" in served and "skill://review/SKILL.md" in served
    assert "skill://author-a-course/SKILL.md" in served
    assert "call `submit_course` only after the person says yes" in served
    assert "Call `submit_card` only after the person says yes." in served
    assert "If anything changes after the preview, show the changed card and ask again." in served
    assert "`memory`" in served and "`issue`" in served and "`correction`" in served and "`concept`" in served
    assert "YAML front matter" in served and "`status: draft`" in served
    assert "Call `decide` only on the reviewer's own word" in served

    discovered = modern_request(client, "server/discover").json()["result"]
    assert discovered["capabilities"]["extensions"] == {"io.modelcontextprotocol/skills": {"directoryRead": True}}
    assert discovered["instructions"] == served
    listed = modern_request(client, "skills/list").json()["result"]["skills"]
    assert [entry["uri"] for entry in listed] == [
        "skill://author-a-course/SKILL.md", "skill://contribute/SKILL.md", "skill://review/SKILL.md"]
    for entry in listed:
        name = entry["frontmatter"]["name"]
        data = (Path(__file__).parents[2] / "skills" / name / "SKILL.md").read_bytes()
        assert entry["resources"] == [{"uri": entry["uri"], "size": len(data),
                                       "digest": "sha256:" + hashlib.sha256(data).hexdigest()}]
        read = modern_request(client, "resources/read", {"uri": entry["uri"]}).json()["result"]
        assert read["contents"][0]["text"].encode() == data
    assert modern_request(client, "skills/list", secret="invalid").status_code == 401


def without_generated_titles(schema):
    """The schema minus its string "title" annotations, which validate nothing.

    mcp 2.3.0 generated a title for every argument and for the arguments object; 2.4.0 omits
    them. The deployed contract is which arguments a client may send, so it holds on both.
    A "title" whose value is a schema is an argument named title and stays.
    """
    if isinstance(schema, dict):
        return {key: without_generated_titles(value) for key, value in schema.items()
                if not (key == "title" and isinstance(value, str))}
    if isinstance(schema, list):
        return [without_generated_titles(item) for item in schema]
    return schema


def test_legacy_connector_replays_deployed_tool_contract(connector, database, monkeypatch):
    """The oracle is the deployed connector run with FakeMemos and invented calls."""
    client, _ = connector
    fixture = json.loads((FIXTURES / "legacy_replay.json").read_text())
    description = mcp_request(client, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in description} == set(fixture["schemas"]) | {
        "submit_card", "get_project_state", "list_my_cards", "my_review_tasks", "list_review_tasks",
        "get_review_card", "decide", "decide_batch", "undo_decision", "record_clarification",
        "propose_change", "card_history", "compare_card_versions", "submit_course", "list_courses", "get_course",
        "get_learning_progress", "get_due_practice", "record_practice_mark", "record_lesson_progress",
    }
    for entry in description:
        if entry["name"] in fixture["schemas"]:
            assert without_generated_titles(entry["inputSchema"]) == \
                without_generated_titles(fixture["schemas"][entry["name"]])

    tokens = {"<memory-created>": "2026-10-09T00:00:01Z",
              "<correction-created>": "2026-10-09T00:00:02Z"}

    def expand(value):
        if isinstance(value, str):
            for token, replacement in tokens.items():
                value = value.replace(token, replacement)
        elif isinstance(value, dict):
            return {key: expand(item) for key, item in value.items()}
        elif isinstance(value, list):
            return [expand(item) for item in value]
        return value

    def unavailable(*args, **kwargs):
        raise psycopg.OperationalError("the invented space is unavailable")

    for case in fixture["calls"]:
        if "unavailable" in case["reply"]:
            monkeypatch.setattr(Store, "pending", unavailable)
        actual = tool(client, case["tool"], case["arguments"])
        if "memo" in actual:
            card_id = actual["memo"].removeprefix("memos/")
            kind = "memory" if case["tool"] == "submit_memory_promotion" else "correction"
            tokens[f"<{kind}-id>"] = card_id
            assert re.fullmatch("[a-f0-9]{32}", card_id)
            with psycopg.connect(database[0]) as conn:
                conn.execute("UPDATE hive_app.cards SET created_at = %s WHERE id = %s",
                             (tokens[f"<{kind}-created>"], card_id))
        assert actual == expand(case["reply"])


def test_pending_listing_reports_project_lookup_outage(connector, monkeypatch):
    """A failed project lookup must say unavailable, never an empty inbox."""
    client, _ = connector

    def down(*args, **kwargs):
        raise psycopg.OperationalError("the invented database is down")

    monkeypatch.setattr(Store, "projects", down)
    assert tool(client, "list_pending_contributions", {"client": "cobalt-kites"}) == {
        "pending": [], "count": 0, "unavailable": ["cobalt-kites"]}
    reply = tool(client, "list_pending_contributions")
    assert reply["error"].startswith("inbox_unavailable") and "pending" not in reply


def test_pending_listing_reports_created_in_utc_whatever_the_session_zone(settings):
    """The legacy reply ends in Z, so a +05:30 session value must be converted, not relabelled."""
    local = datetime(2026, 10, 9, 5, 30, 1, tzinfo=timezone(timedelta(hours=5, minutes=30)))

    class Stub:
        def projects(self, user):
            return [{"slug": "cobalt-kites"}]

        def pending(self, user, project, **kwargs):
            return [{"id": "a" * 32, "project_slug": "cobalt-kites", "proposed_type": "memory",
                     "legacy_content": None, "body": "Invented body.", "created_at": local,
                     "display_author": "Fictional Person"}]

    reply = LegacyNotes(Stub(), settings).pending(Identity("fictional-person", ("sample-kites",)),
                                                 "cobalt-kites", "", 20)
    assert reply["pending"][0]["created"] == "2026-10-09T00:00:01Z"


@pytest.mark.parametrize(("header", "message"), [
    ("type: dbobject", "schema"), ("type: issue\nstatus: approved", "status: draft"),
    ("type: issue\nsince: 2026-02-30", "since"), ("type: issue\nsince: '2026-02-30'", "since"),
    ("type: issue\nsince: 2026-13-01", "since"), ("type: issue\nuntil: 2026-13-01", "until"),
    ("type: issue\ntype: memory", "unique"), ("type: issue\ntags: &topics [a]", "aliases")])
def test_rejects_invalid_draft_header(header, message):
    text = f"---\n{header}\ntitle: T\ndescription: D\nclient: cobalt-kites\n---\nBody\n"
    with pytest.raises(ValueError, match=message):
        parse_draft(text, subject="fictional-person")
