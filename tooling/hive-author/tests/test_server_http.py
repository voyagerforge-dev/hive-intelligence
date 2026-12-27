import pytest
from fastapi.testclient import TestClient

from hiveauthor.config import Settings
from hiveauthor.server import build_http_app

CONFIGURED = {"forge_api": "http://forge/api/v1", "forge_repo": "example/corpus",
              "forge_token": "tok", "forge_kind": "forgejo"}


def test_healthz_and_mcp_mounted():
    app = build_http_app(Settings(**CONFIGURED))
    with TestClient(app) as c:
        assert c.get("/healthz").json() == {"ok": True}
        # A POST, not a GET: a GET opens the server-sent stream and never returns.
        reply = c.post("/mcp", headers={"Accept": "application/json, text/event-stream"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert reply.status_code != 404


@pytest.mark.parametrize(("bind", "host_header", "refused"), [
    ("127.0.0.1", "okf.example.invalid", True),
    ("127.0.0.1", "localhost:8000", False),
    ("0.0.0.0", "okf.example.invalid", False),
])
def test_mcp_host_check_follows_the_bind_address(bind, host_header, refused):
    """Main ran the MCP door's Host check only on loopback; a non-loopback bind sits behind the proxy."""
    app = build_http_app(Settings(**CONFIGURED, host=bind))
    with TestClient(app) as c:
        reply = c.post("/mcp", headers={"Host": host_header, "Accept": "application/json, text/event-stream"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert (reply.status_code == 421) is refused, reply.text


@pytest.mark.parametrize("missing", ["forge_api", "forge_repo", "forge_token"])
def test_refuses_to_start_when_unconfigured(missing):
    """An unset forge_repo built `/repos//issues` and 404'd every submission while the
    contribute path was documented as working. Fail at startup instead of at runtime."""
    cfg = dict(CONFIGURED)
    cfg[missing] = ""
    with pytest.raises(RuntimeError, match=missing):
        build_http_app(Settings(**cfg))


# ---------------------------------------------------------------------------
# Choosing a forge, and a token that rotates. The second is what a GitHub App
# installation token needs: it lasts an hour and this process outlives it.
# ---------------------------------------------------------------------------

def test_forge_kind_selects_the_client():
    from hiveauthor.issue_client import ForgejoIssueClient, GitHubIssueClient
    from hiveauthor.server import _issue_client_factory

    gh = _issue_client_factory(Settings(**{**CONFIGURED, "forge_kind": "github"}))()
    assert isinstance(gh, GitHubIssueClient)
    fj = _issue_client_factory(Settings(**{**CONFIGURED, "forge_kind": "forgejo"}))()
    assert isinstance(fj, ForgejoIssueClient)


def test_an_unknown_forge_kind_is_refused_at_startup():
    """Not defaulted. Guessing wrong sends label IDs to GitHub, or names to Forgejo,
    and the submission fails at the moment a consultant is waiting on it."""
    with pytest.raises(RuntimeError, match="forge_kind"):
        build_http_app(Settings(**{**CONFIGURED, "forge_kind": "gitlab"}))


def test_a_token_file_is_read_per_call_not_at_startup(tmp_path):
    """A GitHub App token lasts an hour; this process runs for days."""
    from hiveauthor.server import _issue_client_factory

    f = tmp_path / "token"
    f.write_text("first\n")
    cfg = {**CONFIGURED, "forge_token": "", "forge_token_file": str(f),
           "forge_kind": "github"}
    client = _issue_client_factory(Settings(**cfg))()

    assert client._token() == "first"       # whitespace stripped
    f.write_text("second\n")
    assert client._token() == "second"      # picked up without a restart


def test_either_a_token_or_a_token_file_satisfies_configuration(tmp_path):
    f = tmp_path / "token"
    f.write_text("tok")
    cfg = {**CONFIGURED, "forge_token": "", "forge_token_file": str(f),
           "forge_kind": "forgejo"}
    build_http_app(Settings(**cfg))          # must not raise


def test_neither_a_token_nor_a_file_still_refuses():
    cfg = {**CONFIGURED, "forge_token": "", "forge_kind": "forgejo"}
    with pytest.raises(RuntimeError, match="forge_token"):
        build_http_app(Settings(**cfg))


def test_a_missing_token_file_fails_at_startup_not_at_submission_time(tmp_path):
    """Reading it once at startup is the only check that can happen before a
    consultant is waiting. A file that appears later is fine; one that never
    existed is a misconfiguration."""
    cfg = {**CONFIGURED, "forge_token": "",
           "forge_token_file": str(tmp_path / "absent"), "forge_kind": "github"}
    with pytest.raises(RuntimeError, match="forge_token_file"):
        build_http_app(Settings(**cfg))
