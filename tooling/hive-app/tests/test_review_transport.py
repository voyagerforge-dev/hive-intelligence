"""Exercise direct confirmation over the actual bidirectional MCP HTTP transport."""

import json
import socket

import anyio
import httpx
import psycopg
import uvicorn
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from test_notes import PROXY_SECRET

from hiveapp.cards import parse_draft
from hiveapp.db import Identity, Store
from hiveapp.web import build_http_app


def test_elicitation_decline_and_accept(settings, database):
    settings = settings.model_copy(update={"connector_proxy_secret": type(settings.session_secret)(PROXY_SECRET)})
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
    identifier = store.file_draft(user, draft, "An invented contribution.")
    app = build_http_app(settings)

    async def exercise():
        accepted = False
        prompts = []

        async def answer(context, params):
            assert isinstance(params, types.ElicitRequestFormParams)
            prompts.append(params.message)
            return types.ElicitResult(action="accept", content={"confirm": accepted})

        config = uvicorn.Config(app, log_level="warning", access_log=False)
        server = uvicorn.Server(config)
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
                        async with (
                            httpx.AsyncClient(headers=headers, trust_env=False) as http,
                            streamable_http_client(url, http_client=http) as (read, write, sid),
                            ClientSession(read, write, elicitation_callback=answer) as session,
                        ):
                            await session.initialize()
                            assert sid() is not None
                            card = await session.call_tool("get_review_card", {"card_id": identifier})
                            assert not card.isError, card.content
                            args = {"card_id": identifier, "version": json.loads(card.content[0].text)["version"],
                                    "action": "approve"}
                            declined = await session.call_tool("decide", args)
                            assert not declined.isError, declined.content
                            assert "not confirmed" in json.loads(declined.content[0].text)["error"]
                            accepted = True
                            approved = await session.call_tool("decide", args)
                            assert not approved.isError, approved.content
                            assert json.loads(approved.content[0].text)["confirmation"] == "elicitation"
                        assert len(prompts) == 2 and all(identifier in prompt for prompt in prompts)
                        assert all("paper ribbon" not in prompt for prompt in prompts)
                finally:
                    server.should_exit = True

    anyio.run(exercise)
    with psycopg.connect(database[0]) as db:
        assert db.execute("SELECT confirmation FROM hive_app.approval_decisions").fetchall() == [("elicitation",)]
