"""Exercise direct confirmation over the actual MCP HTTP transport, for both protocol families."""

import json
import socket

import anyio
import httpx2
import psycopg
import pytest
import uvicorn
from mcp import Client, ClientSession, types
from mcp.client.streamable_http import MCP_SESSION_ID, streamable_http_client

from hive.app.cards import parse_draft
from hive.app.db import Identity, Store
from hive.app.web import build_http_app
from tests.app.test_notes import PROXY_SECRET

PROTOCOLS = [("legacy", True), ("2026-07-28", False)]


async def over_transport(app, settings, protocol, answer, exercise):
    """Run `exercise(call_tool)` against the app over HTTP; return the session ids the server issued."""
    sessions = []

    async def remember_session(response):
        if response.headers.get(MCP_SESSION_ID):
            sessions.append(response.headers[MCP_SESSION_ID])

    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", access_log=False))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(server.serve, [sock])
            try:
                with anyio.fail_after(12):
                    while not server.started:
                        await anyio.sleep(0.01)
                    headers = {"Host": "hive.example.invalid", "X-Hive-Proxy-Secret": PROXY_SECRET,
                               "X-Hive-Subject": "sample-ribbon-reviewer",
                               "X-Hive-Groups": json.dumps(["sample-kites", settings.admin_group])}
                    async with httpx2.AsyncClient(headers=headers, trust_env=False,
                                                  event_hooks={"response": [remember_session]}) as http:
                        transport = streamable_http_client(url, http_client=http)
                        if protocol == "legacy":
                            async with (
                                transport as (read, write),
                                ClientSession(read, write, elicitation_callback=answer) as session,
                            ):
                                await session.initialize()
                                await exercise(session.call_tool)
                        else:
                            async with Client(transport, mode=protocol, elicitation_callback=answer) as client:
                                await exercise(client.call_tool)
            finally:
                server.should_exit = True
    return sessions


def seed_cards(settings, database, count):
    """Contributed cards awaiting review; returns their ids in order."""
    with psycopg.connect(database[0]) as conn:
        conn.execute("TRUNCATE hive_app.approval_decisions, hive_app.card_words, hive_app.retirement_requests, "
                     "hive_app.cards, hive_app.projects, hive_app.hives CASCADE")
    store = Store(database[1], settings.admin_group)
    user = Identity("sample-ribbon-maker", ("sample-kites",))
    store.add_project(user, slug="sample-kites", name="Sample Kites", hive_name="Sample Hive",
                      sign_in_group="sample-kites")
    return [store.file_draft(user, parse_draft(f"""---
type: memory
title: Synthetic ribbon order {number}
description: A sample procedure.
client: sample-kites
---

Put the paper ribbon in the sample drawer.
""", subject=user.subject), "An invented contribution.") for number in range(1, count + 1)]


@pytest.fixture
def review_settings(settings):
    return settings.model_copy(update={"connector_proxy_secret": type(settings.session_secret)(PROXY_SECRET)})


@pytest.mark.parametrize(("protocol", "stateful"), PROTOCOLS)
def test_elicitation_decline_and_accept(review_settings, database, protocol, stateful):
    """A 2025 client confirms over a stateful session; a 2026-07-28 client confirms in the request (MRTR)."""
    [identifier] = seed_cards(review_settings, database, 1)
    app = build_http_app(review_settings)
    prompts = []
    replies = [types.ElicitResult(action="decline"),
               types.ElicitResult(action="accept", content={"confirm": False}),
               types.ElicitResult(action="accept", content={"confirm": True})]

    async def answer(context, params):
        assert isinstance(params, types.ElicitRequestFormParams)
        prompts.append(params.message)
        return replies.pop(0)

    async def review(call_tool):
        card = await call_tool("get_review_card", {"card_id": identifier})
        assert not card.is_error, card.content
        args = {"card_id": identifier, "version": json.loads(card.content[0].text)["version"], "action": "approve"}
        for _ in range(2):
            refused = await call_tool("decide", args)
            assert not refused.is_error, refused.content
            assert json.loads(refused.content[0].text) == {"error": "Decision not confirmed. Nothing changed."}
        approved = await call_tool("decide", args)
        assert not approved.is_error, approved.content
        assert json.loads(approved.content[0].text)["confirmation"] == "elicitation"

    sessions = anyio.run(over_transport, app, review_settings, protocol, answer, review)
    assert bool(sessions) is stateful
    assert len(prompts) == 3 and all(identifier in prompt for prompt in prompts)
    assert all("paper ribbon" not in prompt for prompt in prompts)
    with psycopg.connect(database[0]) as db:
        assert db.execute("SELECT confirmation FROM hive_app.approval_decisions").fetchall() == [("elicitation",)]


@pytest.mark.parametrize(("protocol", "stateful"), PROTOCOLS)
def test_batch_elicitation_decline_and_accept(review_settings, database, protocol, stateful):
    """decide_batch asks once for the whole batch; a declined answer records none of its cards."""
    first, second = seed_cards(review_settings, database, 2)
    app = build_http_app(review_settings)
    prompts = []
    replies = [types.ElicitResult(action="decline"),
               types.ElicitResult(action="accept", content={"confirm": True})]

    async def answer(context, params):
        assert isinstance(params, types.ElicitRequestFormParams)
        prompts.append(params.message)
        return replies.pop(0)

    async def review(call_tool):
        versions = {}
        for identifier in (first, second):
            card = await call_tool("get_review_card", {"card_id": identifier})
            assert not card.is_error, card.content
            versions[identifier] = json.loads(card.content[0].text)["version"]
        decisions = [{"card_id": first, "version": versions[first], "action": "approve"},
                     {"card_id": second, "version": versions[second], "action": "decline",
                      "reason": "already_known"}]
        refused = await call_tool("decide_batch", {"decisions": decisions})
        assert not refused.is_error, refused.content
        assert json.loads(refused.content[0].text) == {"error": "Decision not confirmed. Nothing changed."}
        approved = await call_tool("decide_batch", {"decisions": decisions})
        assert not approved.is_error, approved.content
        assert json.loads(approved.content[0].text)["confirmation"] == "elicitation"

    sessions = anyio.run(over_transport, app, review_settings, protocol, answer, review)
    assert bool(sessions) is stateful
    assert len(prompts) == 2 and all(first in prompt and second in prompt for prompt in prompts)
    with psycopg.connect(database[0]) as db:
        assert db.execute("SELECT confirmation FROM hive_app.approval_decisions").fetchall() == [
            ("elicitation",), ("elicitation",)]


@pytest.mark.parametrize(("protocol", "stateful"), PROTOCOLS)
def test_a_refused_decision_is_a_plain_reply_and_asks_nothing(review_settings, database, protocol, stateful):
    """A store refusal before the prompt comes back as the same JSON reply main gives, not a tool error."""
    [identifier] = seed_cards(review_settings, database, 1)
    app = build_http_app(review_settings)
    prompts = []

    async def answer(context, params):
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"confirm": True})

    async def refuse(call_tool):
        args = {"card_id": identifier, "version": "1." + "0" * 64, "action": "approve"}
        reply = await call_tool("decide", args)
        assert not reply.is_error, reply.content
        assert set(json.loads(reply.content[0].text)) == {"error"}

    anyio.run(over_transport, app, review_settings, protocol, answer, refuse)
    assert prompts == []
    with psycopg.connect(database[0]) as db:
        assert db.execute("SELECT count(*) FROM hive_app.approval_decisions").fetchone() == (0,)
