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
from test_notes import PROXY_SECRET

from hiveapp.cards import parse_draft
from hiveapp.db import Identity, Store
from hiveapp.web import build_http_app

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


def seed_card(settings, database):
    """One contributed card awaiting review; returns its id."""
    with psycopg.connect(database[0]) as conn:
        conn.execute("TRUNCATE hive_app.approval_decisions, hive_app.card_words, hive_app.retirement_requests, "
                     "hive_app.cards, hive_app.projects, hive_app.hives CASCADE")
    store = Store(database[1], settings.admin_group)
    user = Identity("sample-ribbon-maker", ("sample-kites",))
    store.add_project(user, slug="sample-kites", name="Sample Kites", hive_name="Sample Hive",
                      sign_in_group="sample-kites")
    draft = parse_draft("""---
type: memory
title: Synthetic ribbon order
description: A sample procedure.
client: sample-kites
---

Put the paper ribbon in the sample drawer.
""", subject=user.subject)
    return store.file_draft(user, draft, "An invented contribution.")


@pytest.fixture
def review_settings(settings):
    return settings.model_copy(update={"connector_proxy_secret": type(settings.session_secret)(PROXY_SECRET)})


@pytest.mark.parametrize(("protocol", "stateful"), PROTOCOLS)
def test_elicitation_decline_and_accept(review_settings, database, protocol, stateful):
    """A 2025 client confirms over a stateful session; a 2026-07-28 client confirms in the request (MRTR)."""
    identifier = seed_card(review_settings, database)
    app = build_http_app(review_settings)
    state = {"accept": False}
    prompts = []

    async def answer(context, params):
        assert isinstance(params, types.ElicitRequestFormParams)
        prompts.append(params.message)
        return types.ElicitResult(action="accept", content={"confirm": state["accept"]})

    async def review(call_tool):
        card = await call_tool("get_review_card", {"card_id": identifier})
        assert not card.is_error, card.content
        args = {"card_id": identifier, "version": json.loads(card.content[0].text)["version"], "action": "approve"}
        declined = await call_tool("decide", args)
        assert not declined.is_error, declined.content
        assert "not confirmed" in json.loads(declined.content[0].text)["error"]
        state["accept"] = True
        approved = await call_tool("decide", args)
        assert not approved.is_error, approved.content
        assert json.loads(approved.content[0].text)["confirmation"] == "elicitation"

    sessions = anyio.run(over_transport, app, review_settings, protocol, answer, review)
    assert bool(sessions) is stateful
    assert len(prompts) == 2 and all(identifier in prompt for prompt in prompts)
    assert all("paper ribbon" not in prompt for prompt in prompts)
    with psycopg.connect(database[0]) as db:
        assert db.execute("SELECT confirmation FROM hive_app.approval_decisions").fetchall() == [("elicitation",)]


@pytest.mark.parametrize(("protocol", "stateful"), PROTOCOLS)
def test_a_refused_decision_is_a_plain_reply_and_asks_nothing(review_settings, database, protocol, stateful):
    """A store refusal before the prompt comes back as the same JSON reply main gives, not a tool error."""
    identifier = seed_card(review_settings, database)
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
