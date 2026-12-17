"""What the MCP door says about its tools, and what it actually lets a caller do.

Every test here drives the installed `hiveserve` console script the way a connector does: a
real MCP session over stdio or streamable HTTP, with the Postgres ledger read back directly
rather than through the server under test.

Two different things are checked, and the difference is the point:

* **Annotations are claims.** `title`, `readOnlyHint`, `destructiveHint`, `idempotentHint` and
  `openWorldHint` tell a client how to present a tool and when to ask before calling it. The
  MCP specification calls every one of them a hint and tells clients not to trust them from an
  untrusted server. So the tests hold each claim against the ledger: a tool labelled read-only
  must change nothing, and one labelled additive must only add rows.
* **The tool profile is a control.** Under `TOOL_PROFILE=retrieval` the ledger and memory tools
  are never registered: they are absent from `tools/list` and a call to one is refused as an
  unknown tool, whatever the client does with annotations, and no ledger connection is opened.
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import anyio
import httpx
import httpx2
import psycopg
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.client.streamable_http import streamable_http_client
from psycopg.rows import dict_row

CORPUS = Path(__file__).parent / "fixtures" / "corpus"
RECORDS = Path(__file__).parent / "fixtures" / "records"

RETRIEVAL_TOOLS = {"list_concepts", "find_concepts", "get_card", "resolve", "find_db_objects",
                   "find_records", "get_record", "get_asset"}
LEDGER_TOOLS = {"start_objective", "list_objectives", "get_objective", "append_entry",
                "set_status", "record_quiz_result", "remember", "recall", "forget", "promote"}

# The truthful label of each tool, written out by hand from what its ledger code does, and
# never derived from the server under test. Destructive is the specification's sense: anything
# that is not purely additive. set_status and promote overwrite a value in place and keep no
# record of the old one; forget deletes the row. Repeating one of those three changes nothing
# further apart from the server's own updated_at stamp, so they are idempotent, while each of
# the additive four writes a new row every time it is called.
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True,
             "openWorldHint": False}
ADDITIVE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False,
            "openWorldHint": False}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True,
               "openWorldHint": False}
EXPECTED_HINTS = {
    "list_concepts": READ_ONLY, "find_concepts": READ_ONLY, "get_card": READ_ONLY,
    "resolve": READ_ONLY, "find_db_objects": READ_ONLY,
    "find_records": READ_ONLY, "get_record": READ_ONLY, "get_asset": READ_ONLY,
    "list_objectives": READ_ONLY, "get_objective": READ_ONLY, "recall": READ_ONLY,
    "start_objective": ADDITIVE, "append_entry": ADDITIVE, "record_quiz_result": ADDITIVE,
    "remember": ADDITIVE,
    "set_status": DESTRUCTIVE, "promote": DESTRUCTIVE, "forget": DESTRUCTIVE,
}

# Arguments each ledger tool accepts, so that a refusal can only mean the tool is not there:
# a registered tool given these would run, and the additive ones would write a row.
VALID_LEDGER_CALLS = {
    "start_objective": {"mode": "investigate", "goal": "why is calibration drifting"},
    "list_objectives": {},
    "get_objective": {"objective_id": "0" * 32},
    "append_entry": {"objective_id": "0" * 32, "kind": "note", "content": "c"},
    "set_status": {"objective_id": "0" * 32, "status": "done"},
    "record_quiz_result": {"objective_id": "0" * 32,
                           "concept_id": "widget/calibration-routine", "score": 1.0},
    "remember": {"text": "alpha calibrates tighter", "client": "alpha"},
    "recall": {},
    "forget": {"memory_id": "0" * 32},
    "promote": {"memory_id": "0" * 32},
}


def _hiveserve() -> str:
    # The interpreter's own bin directory, and only there: what is under test is the console
    # script this environment installs, the thing a connector configuration names.
    exe = shutil.which("hiveserve", path=str(Path(sys.executable).parent))
    assert exe, "hiveserve console script is not installed in this environment"
    return exe


def _settings_env(**overrides: str) -> dict[str, str]:
    """The server's settings, on top of the MCP SDK's minimal inherited environment.

    Nothing else from the test runner's environment reaches the server: a developer's own
    TYPESAFE_API_KEY or TOOL_PROFILE would otherwise decide what these tests observe.
    """
    return {**get_default_environment(),
            "CONCEPTS_DIR": str(CORPUS / "concepts"), "CLIENTS_DIR": str(CORPUS / "clients"),
            **overrides}


def _payload(result):
    """The JSON a tool returned. A list comes back structured, a dict as text."""
    assert not result.is_error, result.content
    if result.structured_content is not None:
        return result.structured_content.get("result", result.structured_content)
    return json.loads(result.content[0].text)


def _refusal(result) -> str:
    assert result.is_error, f"expected a refusal, got {result.content}"
    return result.content[0].text


def _over_stdio(tmp_path, env, session_fn):
    """Run `session_fn(session)` against `hiveserve serve --stdio` and return its result.

    From `tmp_path`, because `env_file=".env"` resolves against the working directory and a
    developer's own `.env` would otherwise configure the server under test.
    """
    params = StdioServerParameters(command=_hiveserve(), args=["serve", "--stdio"], env=env,
                                   cwd=str(tmp_path))

    async def run():
        with anyio.fail_after(60):
            async with stdio_client(params) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                return await session_fn(session)

    return anyio.run(run)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def _http_server(tmp_path, env):
    """`hiveserve serve --http` on a free loopback port, stopped by its own pid afterwards."""
    port = _free_port()
    log = tmp_path / "hiveserve-http.log"
    with log.open("wb") as sink:
        proc = subprocess.Popen(
            [_hiveserve(), "serve", "--http"], cwd=str(tmp_path), stdout=sink, stderr=sink,
            env={**env, "HOST": "127.0.0.1", "PORT": str(port)})
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while True:
            if proc.poll() is not None:
                pytest.fail(f"hiveserve exited {proc.returncode}:\n{log.read_text()}")
            try:
                if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if time.monotonic() > deadline:
                pytest.fail(f"hiveserve never answered /healthz:\n{log.read_text()}")
            time.sleep(0.2)
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)


def _over_http(base, session_fn, identity=None):
    """Run `session_fn(session)` over streamable HTTP, optionally as a proxy-set identity."""
    headers = {"x-forwarded-email": identity} if identity else {}

    async def run():
        with anyio.fail_after(60):
            async with httpx2.AsyncClient(headers=headers, timeout=30) as http, \
                    streamable_http_client(f"{base}/mcp", http_client=http) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                return await session_fn(session)

    return anyio.run(run)


def _ledger_rows(dsn) -> dict[str, list[dict]]:
    """Every ledger row, read directly, so nothing under test can shade the answer."""
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return {table: conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()
                for table in ("objective", "entry", "memory")}


def _hints(tool) -> dict[str, bool | None]:
    a = tool.annotations
    return {"readOnlyHint": a.read_only_hint, "destructiveHint": a.destructive_hint,
            "idempotentHint": a.idempotent_hint, "openWorldHint": a.open_world_hint}


async def _list_tools(session):
    return (await session.list_tools()).tools


# --------------------------------------------------------------------------
# Labels
# --------------------------------------------------------------------------

def test_every_tool_is_listed_with_a_title_and_its_truthful_hints(tmp_path, ledger_dsn):
    tools = _over_stdio(tmp_path, _settings_env(LEDGER_DSN=ledger_dsn), _list_tools)

    assert {t.name for t in tools} == set(EXPECTED_HINTS)
    for tool in tools:
        assert tool.annotations is not None, f"{tool.name} is listed without annotations"
        # `title` is what current clients display; `annotations.title` is where clients of
        # the 2025-03-26 protocol look. The two must not disagree.
        assert tool.title and tool.annotations.title == tool.title, tool.name
        assert _hints(tool) == EXPECTED_HINTS[tool.name], tool.name


@pytest.mark.parametrize("env_override,expected", [
    ({}, False),                                              # keyless: no layer at all
    ({"TYPESAFE_API_KEY": "unused-by-list-tools"}, True),      # the validated model is postured
    ({"TYPESAFE_API_KEY": "unused-by-list-tools",              # an undeclared model is never called
      "SYSTEMONE_MODEL": "acme-typer-3"}, False),
    ({"TYPESAFE_API_KEY": "unused-by-list-tools",              # an operator-declared posture is honoured
      "SYSTEMONE_MODEL": "acme-typer-3",
      "SYSTEMONE_CALIBRATED_MODELS": "acme-typer-3"}, True),
], ids=["keyless", "postured", "unpostured", "declared-postured"])
def test_find_concepts_claims_an_open_world_only_when_the_layer_can_call_out(
        tmp_path, ledger_dsn, env_override, expected):
    """`find_concepts` claims an open world only when a search would actually egress.

    The TypeSafe key enables the layer, but an un-postured model is never called - every model
    read returns before the provider - so an open-world claim for it would be false. The key
    and model are never used here: listing tools makes no call. Only `find_concepts` consults
    the layer, so it alone can change its claim.
    """
    env = _settings_env(LEDGER_DSN=ledger_dsn, **env_override)
    tools = {t.name: t for t in _over_stdio(tmp_path, env, _list_tools)}

    assert tools["find_concepts"].annotations.open_world_hint is expected
    assert {name for name, t in tools.items() if t.annotations.open_world_hint} == (
        {"find_concepts"} if expected else set())


# --------------------------------------------------------------------------
# The full profile, which is the default: the labels hold against the ledger
# --------------------------------------------------------------------------

def test_full_profile_tools_change_the_ledger_exactly_as_labelled(tmp_path, clean_ledger):
    """Reads leave every row as it was, additive tools add rows, destructive ones replace or
    delete - and nothing stops the destructive ones. A hint is advice to the client, never a
    gate on the server: `forget` is labelled destructive and runs regardless."""
    env = _settings_env(LEDGER_DSN=clean_ledger)

    async def session_fn(s):
        async def call(name, args):
            return _payload(await s.call_tool(name, args))

        seen: dict = {}
        objective = await call("start_objective", {"mode": "learn", "goal": "calibration"})
        seen["after_start"] = _ledger_rows(clean_ledger)
        await call("append_entry", {"objective_id": objective["id"], "kind": "plan",
                                    "content": "read the calibration card"})
        await call("record_quiz_result", {"objective_id": objective["id"],
                                          "concept_id": "widget/calibration-routine",
                                          "score": 0.8})
        memory = await call("remember", {"text": "alpha calibrates tighter", "client": "alpha"})
        seen["after_adds"] = _ledger_rows(clean_ledger)

        await call("list_objectives", {})
        await call("get_objective", {"objective_id": objective["id"]})
        await call("recall", {"query": "calibrates"})
        await call("find_concepts", {"query": "calibration", "client": "alpha"})
        await call("resolve", {"ids": ["widget/calibration-routine"], "client": "alpha"})
        seen["after_reads"] = _ledger_rows(clean_ledger)

        await call("set_status", {"objective_id": objective["id"], "status": "done"})
        await call("promote", {"memory_id": memory["id"]})
        seen["after_replaces"] = _ledger_rows(clean_ledger)
        seen["forgot"] = await call("forget", {"memory_id": memory["id"]})
        seen["after_forget"] = _ledger_rows(clean_ledger)
        return seen

    seen = _over_stdio(tmp_path, env, session_fn)

    assert [len(seen["after_start"][t]) for t in ("objective", "entry", "memory")] == [1, 0, 0]
    assert [len(seen["after_adds"][t]) for t in ("objective", "entry", "memory")] == [1, 2, 1]
    assert seen["after_reads"] == seen["after_adds"], "a read-only tool changed the ledger"

    replaced = seen["after_replaces"]
    assert replaced["objective"][0]["status"] == "done"
    assert replaced["memory"][0]["visibility"] == "promotion_requested"
    # Overwritten in place: no entry records the status or visibility that was there before.
    assert replaced["entry"] == seen["after_reads"]["entry"]

    assert seen["forgot"] == {"deleted": True}
    assert seen["after_forget"]["memory"] == []


def test_full_profile_over_http_scopes_ledger_rows_to_the_trusted_identity(tmp_path,
                                                                           clean_ledger):
    """The control the full profile does have is owner scoping, keyed on IDENTITY_HEADER.

    It is only as good as whatever sets that header: nothing here authenticates anyone, which
    is why a remote deployment needs an authenticating proxy in front that sets the header and
    strips it inbound.
    """
    with _http_server(tmp_path, _settings_env(LEDGER_DSN=clean_ledger)) as base:
        async def alice_remembers(s):
            return _payload(await s.call_tool("remember", {"text": "alice's private note"}))

        memory = _over_http(base, alice_remembers, identity="alice@example.invalid")

        async def bob_tries(s):
            return (_payload(await s.call_tool("recall", {})),
                    _payload(await s.call_tool("forget", {"memory_id": memory["id"]})))

        bob_recall, bob_forget = _over_http(base, bob_tries, identity="bob@example.invalid")

    assert memory["owner"] == "alice@example.invalid"
    assert bob_recall == [] and bob_forget == {"deleted": False}
    assert [m["id"] for m in _ledger_rows(clean_ledger)["memory"]] == [memory["id"]]


# --------------------------------------------------------------------------
# The retrieval profile: the ledger and memory tools do not exist
# --------------------------------------------------------------------------

def test_retrieval_profile_serves_only_retrieval_tools_and_needs_no_ledger(tmp_path):
    env = _settings_env(TOOL_PROFILE="retrieval")      # and no LEDGER_DSN at all

    async def session_fn(s):
        tools = (await s.list_tools()).tools
        shared = _payload(await s.call_tool("find_concepts", {"query": "calibration"}))
        scoped = _payload(await s.call_tool("find_concepts",
                                            {"query": "calibration", "client": "alpha"}))
        return tools, shared, scoped

    tools, shared, scoped = _over_stdio(tmp_path, env, session_fn)

    assert {t.name for t in tools} == RETRIEVAL_TOOLS
    assert all(t.annotations.read_only_hint is True for t in tools)
    assert [h["id"] for h in shared] == ["widget/calibration-routine"]
    # Client context is still retrieval context here, exactly as in the full profile.
    assert [h["id"] for h in scoped] == ["widget/calibration-routine",
                                         "clients/alpha/memory/calibration-override",
                                         "clients/alpha/issues/1001-tolerance-drift"]


def test_retrieval_profile_refuses_every_ledger_tool_and_writes_nothing(tmp_path, clean_ledger):
    """LEDGER_DSN is set, as it is for an operator who copied a full profile's settings: the
    profile still opens no ledger, so arguments that would write are refused unexecuted."""
    env = _settings_env(TOOL_PROFILE="retrieval", LEDGER_DSN=clean_ledger)

    async def session_fn(s):
        return {name: _refusal(await s.call_tool(name, args))
                for name, args in VALID_LEDGER_CALLS.items()}

    refusals = _over_stdio(tmp_path, env, session_fn)

    assert set(refusals) == LEDGER_TOOLS
    for name, text in refusals.items():
        assert text == f"Unknown tool: {name}", text
    assert _ledger_rows(clean_ledger) == {"objective": [], "entry": [], "memory": []}


@pytest.mark.parametrize("ledger_dsn_set", [False, True], ids=["no-dsn", "dsn-set"])
def test_retrieval_profile_over_http_is_the_read_only_remote_connector(tmp_path, request,
                                                                       ledger_dsn_set):
    """The shape a remote connector takes: streamable HTTP, and no ledger behind it.

    With LEDGER_DSN set as well, the /metrics ledger gauge is the one place a connection
    would show: the collector counts rows through whatever factory it was given.
    """
    dsn = request.getfixturevalue("clean_ledger") if ledger_dsn_set else None
    env = _settings_env(TOOL_PROFILE="retrieval", **({"LEDGER_DSN": dsn} if dsn else {}))
    with _http_server(tmp_path, env) as base:
        async def session_fn(s):
            tools = (await s.list_tools()).tools
            return tools, _refusal(await s.call_tool("remember", {"text": "alpha note"}))

        tools, refusal = _over_http(base, session_fn, identity="alice@example.invalid")
        scrape = httpx.get(f"{base}/metrics", timeout=10).text

    assert {t.name for t in tools} == RETRIEVAL_TOOLS
    assert refusal == "Unknown tool: remember"
    # The corpus gauges still report - an alert on them is how an empty mount gets noticed -
    # and the ledger gauge has nothing to count rather than failing the whole sample.
    assert 'hive_corpus_cards{product="widget"' in scrape
    assert "hive_ledger_rows{" not in scrape
    if dsn:
        assert _ledger_rows(dsn) == {"objective": [], "entry": [], "memory": []}


# --------------------------------------------------------------------------
# Records
# --------------------------------------------------------------------------

def test_records_are_found_and_read_in_the_selected_client_context(tmp_path):
    env = _settings_env(TOOL_PROFILE="retrieval", CLIENTS_DIR=str(RECORDS / "clients"),
                        RECORDS_DIR=str(RECORDS / "shared"))

    async def session_fn(s):
        async def call(name, args):
            return _payload(await s.call_tool(name, args))

        hits = await call("find_records", {"query": "sprocket queue name", "client": "alpha"})
        row = await call("get_record", {"record_id": hits[0]["id"], "client": "alpha"})
        unscoped = await call("find_records", {"query": "sprocket queue name"})
        refused = await call("get_record", {"record_id": hits[0]["id"]})
        listed = await call("list_concepts", {"client": "alpha"})
        return hits, row, unscoped, refused, listed

    hits, row, unscoped, refused, listed = _over_stdio(tmp_path, env, session_fn)

    assert hits[0]["id"] == "alpha/doc/widget-design@v1.10#t1.r1"
    assert row["fields"]["Queue name"] == "WID_SPROCKET_QUEUE"
    assert {h["record"] for h in unscoped} == {"widget/doc/handbook"}
    assert refused["found"] is False and "WID_SPROCKET" not in json.dumps(refused)
    assert not [c for c in listed if "widget-design" in c["id"]]


@pytest.mark.parametrize("given", ["nowhere", RECORDS / "shared" / "widget"])
def test_a_records_dir_that_leads_to_no_record_refuses_naming_the_setting(tmp_path, given):
    env = _settings_env(TOOL_PROFILE="retrieval", RECORDS_DIR=str(tmp_path / given))
    r = subprocess.run([_hiveserve(), "serve", "--stdio"], env=env, cwd=str(tmp_path),
                       stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       check=False, timeout=60)

    assert r.returncode == 1, r.stdout + r.stderr
    assert "Traceback" not in r.stderr, r.stderr
    assert "RECORDS_DIR" in r.stderr, r.stderr


def test_a_missing_assets_dir_refuses_naming_the_setting(tmp_path):
    missing = tmp_path / "missing-assets"
    env = _settings_env(TOOL_PROFILE="retrieval", ASSETS_DIR=str(missing))
    r = subprocess.run([_hiveserve(), "serve", "--stdio"], env=env, cwd=str(tmp_path),
                       stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       check=False, timeout=60)

    assert r.returncode == 1, r.stdout + r.stderr
    assert "Traceback" not in r.stderr, r.stderr
    assert "ASSETS_DIR" in r.stderr, r.stderr


# --------------------------------------------------------------------------
# Misconfiguration is loud
# --------------------------------------------------------------------------

@pytest.mark.parametrize("transport", ["--stdio", "--http"])
@pytest.mark.parametrize("value", ["read-only", "", "RETRIEVAL", " full "])
def test_an_unknown_tool_profile_refuses_naming_the_setting(tmp_path, transport, value):
    """Refused before the LEDGER_DSN check, which is not set here: an operator reaching for
    the read-only profile is told about TOOL_PROFILE, not about a ledger they meant to drop.

    Empty refuses too. Unset is the default, `full`; a value that templated out to nothing is
    not assumed to mean the profile that writes.
    """
    env = {**_settings_env(TOOL_PROFILE=value), "HOST": "127.0.0.1", "PORT": "1"}
    # stdin closed and port 1 unbindable, so a refusal that regressed ends instead of serving.
    r = subprocess.run([_hiveserve(), "serve", transport], env=env, cwd=str(tmp_path),
                       stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       check=False, timeout=60)

    assert r.returncode == 1, r.stdout + r.stderr
    assert "Traceback" not in r.stderr, r.stderr
    assert f"TOOL_PROFILE is {value!r}" in r.stderr, r.stderr
    assert "LEDGER_DSN is not set" not in r.stderr, r.stderr
