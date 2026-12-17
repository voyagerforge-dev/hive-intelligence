"""What the MCP door says about its two tools, and what it actually lets a caller do.

Every test here drives the installed `hiveauthor` console script the way a connector does - a real
MCP session over streamable HTTP - pointed at an isolated mock forge on loopback. Nothing reaches
a real forge: the credential in flight is `mock-token`, and the only HTTP the server under test
makes goes to the mock.

Two different things are checked, and the difference is the point:

* **Annotations are claims.** `title`, `readOnlyHint`, `destructiveHint`, `idempotentHint` and
  `openWorldHint` tell a client how to present a tool and when to ask before calling it. The MCP
  specification calls every one of them a hint and tells clients not to trust them from an
  untrusted server. So the tests hold each claim against what the mock forge actually receives: a
  call labelled not read-only must file an issue, one labelled not idempotent must file a new
  issue when repeated, and one labelled open world must reach the forge, which is outside this
  server.
* **The authorized path is what the server trusts.** The submitter comes from the trusted
  identity header, never from a tool argument; without one it resolves to the configured default.
  Both tools are exercised through that path.
"""
from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Self

import anyio
import httpx
import httpx2
import pytest
from mcp import ClientSession
from mcp.client.stdio import get_default_environment
from mcp.client.streamable_http import streamable_http_client

REPO = "example/corpus"
IDENTITY = "ops@corpus.dev"

# The truthful label of each tool, written out by hand from what the forge code does, and never
# derived from the server under test. Both tools POST one new issue on an external forge: never
# read-only, never closed-world, purely additive (the forge only gains an issue), and never
# idempotent - the forge has no dedup, so every accepted call files a new issue with a new number.
ADDITIVE_OPEN_WORLD = {"readOnlyHint": False, "destructiveHint": False,
                       "idempotentHint": False, "openWorldHint": True}
EXPECTED_HINTS = {
    "submit_memory_promotion": ADDITIVE_OPEN_WORLD,
    "submit_correction": ADDITIVE_OPEN_WORLD,
}
EXPECTED_TITLES = {
    "submit_memory_promotion": "Submit Memory Promotion",
    "submit_correction": "Submit Correction",
}


def _hiveauthor() -> str:
    # The interpreter's own bin directory, and only there: what is under test is the console
    # script this environment installs, the thing a connector configuration names.
    exe = shutil.which("hiveauthor", path=str(Path(sys.executable).parent))
    assert exe, "hiveauthor console script is not installed in this environment"
    return exe


def _settings_env(forge_port: int, **overrides: str) -> dict[str, str]:
    """The server's settings, on top of the MCP SDK's minimal inherited environment.

    Nothing else from the test runner's environment reaches the server: a developer's own
    FORGE_API or OKF_DEFAULT_OWNER would otherwise decide what these tests observe. The forge is
    the mock, so whatever a submission really did lands where the test can read it back.
    """
    return {**get_default_environment(),
            "FORGE_KIND": "forgejo",
            "FORGE_API": f"http://127.0.0.1:{forge_port}/api/v1",
            "FORGE_REPO": REPO,
            "FORGE_TOKEN": "mock-token",
            "IDENTITY_HEADER": "cf-access-authenticated-user-email",
            "OKF_DEFAULT_OWNER": "local-operator",
            **overrides}


class MockForge:
    """A one-repository Forgejo-shaped forge on loopback.

    Serves exactly what the issue client consumes: label lookup (names -> ids) and issue
    creation. Every request that parses - method and route, whatever it was - is recorded, so
    a test can hold the annotations against what really happened and prove the server sent
    this forge nothing else: a filing call must be exactly one labels GET and one issues POST,
    nothing more, and a verb the server never issues still lands in the record.
    """

    def __init__(self) -> None:
        self.issues: list[dict] = []
        self.requests: list[tuple[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: object) -> None:
                pass

            def _route(self) -> str:
                return self.path.split("?", 1)[0]

            def parse_request(self) -> bool:
                parsed = super().parse_request()
                if parsed:
                    self.server.forge.requests.append(  # type: ignore[attr-defined]
                        (self.command, self._route()))
                return parsed

            def _send(self, code: int, payload: object) -> None:
                body = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                if self._route() == f"/api/v1/repos/{REPO}/labels":
                    self._send(200, [{"name": "hive-memory", "id": 41},
                                     {"name": "hive-correction", "id": 42}])
                else:
                    self._send(404, {"message": "not found"})

            def do_POST(self) -> None:
                if self._route() == f"/api/v1/repos/{REPO}/issues":
                    body = self.rfile.read(int(self.headers["Content-Length"]))
                    payload: dict = json.loads(body)
                    number = len(self.server.forge.issues) + 1  # type: ignore[attr-defined]
                    record = {"authorization": self.headers.get("Authorization"),
                              **payload, "number": number,
                              "html_url": f"http://mock-forge/issues/{number}"}
                    self.server.forge.issues.append(record)  # type: ignore[attr-defined]
                    self._send(201, {"number": number, "html_url": record["html_url"]})
                else:
                    self._send(404, {"message": "not found"})

        self._server = HTTPServer(("127.0.0.1", 0), Handler)
        self._server.forge = self  # type: ignore[attr-defined]
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._thread.join(timeout=5)
        self._server.server_close()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def _author_server(tmp_path, forge_port: int):
    """`hiveauthor` on a free loopback port, pointed at the mock forge.

    From `tmp_path`, because `env_file=".env"` resolves against the working directory and a
    developer's own `.env` would otherwise configure the server under test.
    """
    port = _free_port()
    log = tmp_path / "hiveauthor.log"
    with log.open("wb") as sink:
        proc = subprocess.Popen([_hiveauthor()], cwd=str(tmp_path), stdout=sink, stderr=sink,
                                env=_settings_env(forge_port, HOST="127.0.0.1",
                                                  PORT=str(port)))
    base = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 30
        while True:
            if proc.poll() is not None:
                pytest.fail(f"hiveauthor exited {proc.returncode}:\n{log.read_text()}")
            try:
                if httpx.get(f"{base}/healthz", timeout=1).status_code == 200:
                    break
            except httpx.TransportError:
                pass
            if time.monotonic() > deadline:
                pytest.fail(f"hiveauthor never answered /healthz:\n{log.read_text()}")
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
    headers = {"cf-access-authenticated-user-email": identity} if identity else {}

    async def run():
        with anyio.fail_after(60):
            async with httpx2.AsyncClient(headers=headers, timeout=30) as http, \
                    streamable_http_client(f"{base}/mcp", http_client=http) as (read, write), \
                    ClientSession(read, write) as session:
                await session.initialize()
                return await session_fn(session)

    return anyio.run(run)


def _payload(result):
    """The JSON a tool returned. A list comes back structured, a dict as text."""
    assert not result.is_error, result.content
    if result.structured_content is not None:
        return result.structured_content.get("result", result.structured_content)
    return json.loads(result.content[0].text)


def _hints(tool) -> dict[str, bool | None]:
    a = tool.annotations
    return {"readOnlyHint": a.read_only_hint, "destructiveHint": a.destructive_hint,
            "idempotentHint": a.idempotent_hint, "openWorldHint": a.open_world_hint}


async def _list_tools(session):
    return (await session.list_tools()).tools


# --------------------------------------------------------------------------
# Labels
# --------------------------------------------------------------------------

def test_every_tool_is_listed_with_a_title_and_its_truthful_hints(tmp_path):
    with MockForge() as forge, _author_server(tmp_path, forge.port) as base:
        tools = _over_http(base, _list_tools)

    assert {t.name for t in tools} == set(EXPECTED_HINTS)
    for tool in tools:
        assert tool.annotations is not None, f"{tool.name} is listed without annotations"
        # `title` is what current clients display; `annotations.title` is where clients of
        # the 2025-03-26 protocol look. The two must not disagree.
        assert tool.title == EXPECTED_TITLES[tool.name], tool.name
        assert tool.annotations.title == tool.title, tool.name
        assert _hints(tool) == EXPECTED_HINTS[tool.name], tool.name


# --------------------------------------------------------------------------
# The authorized call path, held against the mock forge
# --------------------------------------------------------------------------

def _call_memory_promotion(session):
    return session.call_tool("submit_memory_promotion", {
        "client": "alpha", "product": "widgets", "title": "Second scan",
        "lesson": "Alpha requires a second scan."})


def _call_correction(session):
    return session.call_tool("submit_correction", {
        "target_concept_id": "sprockets/data-requirements",
        "corrected_fact": "Duplicate slots are not allowed.",
        "rationale": "Per the guide."})


def test_memory_promotion_files_one_issue_under_the_identity_header(tmp_path):
    with MockForge() as forge, _author_server(tmp_path, forge.port) as base:
        result = _over_http(base, _call_memory_promotion, identity=IDENTITY)

    filed = _payload(result)
    assert filed == {"number": 1, "url": "http://mock-forge/issues/1"}
    # One labels GET and one issues POST, nothing else: the observable proof that a filing
    # call only adds an issue and sent the forge nothing else.
    assert forge.requests == [("GET", f"/api/v1/repos/{REPO}/labels"),
                              ("POST", f"/api/v1/repos/{REPO}/issues")]
    (issue,) = forge.issues
    assert issue["authorization"] == "Bearer mock-token", \
        "the credential in flight is the mock's, nothing real"
    assert issue["title"] == "[memory] Second scan"
    assert issue["labels"] == [41], "hive-memory resolved to the forge's id for it"
    assert f"_Submitted via hive-author by {IDENTITY}._" in issue["body"]
    assert "### Client\n\nalpha" in issue["body"]


def test_correction_files_one_issue_under_the_identity_header(tmp_path):
    with MockForge() as forge, _author_server(tmp_path, forge.port) as base:
        result = _over_http(base, _call_correction, identity=IDENTITY)

    filed = _payload(result)
    assert filed == {"number": 1, "url": "http://mock-forge/issues/1"}
    assert forge.requests == [("GET", f"/api/v1/repos/{REPO}/labels"),
                              ("POST", f"/api/v1/repos/{REPO}/issues")]
    (issue,) = forge.issues
    assert issue["authorization"] == "Bearer mock-token"
    assert issue["title"] == "[correction] sprockets/data-requirements"
    assert issue["labels"] == [42], "hive-correction resolved to the forge's id for it"
    assert f"_Submitted via hive-author by {IDENTITY}._" in issue["body"]
    assert "### Target concept id\n\nsprockets/data-requirements" in issue["body"]


def test_repeating_a_call_files_another_issue(tmp_path):
    """idempotentHint is false truthfully: the forge has no dedup, so a repeat is a new issue."""
    with MockForge() as forge, _author_server(tmp_path, forge.port) as base:
        async def twice(session):
            first = _payload(await _call_memory_promotion(session))
            second = _payload(await _call_memory_promotion(session))
            return first, second

        first, second = _over_http(base, twice, identity=IDENTITY)

    assert first["number"] == 1 and second["number"] == 2
    assert second["number"] != first["number"]
    assert len(forge.issues) == 2
    # A fresh issue client per submission means a fresh label cache too: the lookup runs for
    # each call, which is what keeps a label added between submissions from being missed.
    assert forge.requests == [("GET", f"/api/v1/repos/{REPO}/labels"),
                              ("POST", f"/api/v1/repos/{REPO}/issues"),
                              ("GET", f"/api/v1/repos/{REPO}/labels"),
                              ("POST", f"/api/v1/repos/{REPO}/issues")]


def test_without_an_identity_header_the_submitter_is_the_default_owner(tmp_path):
    """The header is the only channel for who files: no argument names a submitter."""
    with MockForge() as forge, _author_server(tmp_path, forge.port) as base:
        _over_http(base, _call_memory_promotion)

    (issue,) = forge.issues
    assert "_Submitted via hive-author by local-operator._" in issue["body"]
    assert "by ops@corpus.dev" not in issue["body"]
    assert forge.requests == [("GET", f"/api/v1/repos/{REPO}/labels"),
                              ("POST", f"/api/v1/repos/{REPO}/issues")]