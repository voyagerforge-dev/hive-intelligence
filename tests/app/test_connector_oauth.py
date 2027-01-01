import json
import re
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import psycopg
import pytest
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from pydantic import SecretStr

from hive.app.db import Identity, Store
from hive.app.web import build_http_app
from tests.app.test_shell import Provider, csrf_from

REDIRECT = "https://assistant.example.invalid/callback"
DOCUMENT = "https://assistant.example.invalid/client.json"
VERIFIER = "cobalt-kites-" * 5


@pytest.fixture
def connector(settings, database, monkeypatch):
    settings = settings.model_copy(update={
        "connector_encryption_key": SecretStr(Fernet.generate_key().decode()),
        "connector_client_metadata_ids": {DOCUMENT},
    })
    provider = Provider(settings, monkeypatch)
    store = Store(database[1])
    admin = Identity("fictional-admin", ("sample-admins",))
    suffix = uuid4().hex[:6]
    projects = [f"{project}-{suffix}" for project in ("cobalt-kites", "plum-robots")]
    for project, group in zip(projects, ("sample-kites", "sample-robots"), strict=True):
        store.add_project(admin, slug=project, name=project, hive_name="Paper Insects", sign_in_group=group)
    with TestClient(build_http_app(settings), base_url=settings.public_origin, follow_redirects=False) as browser:
        yield browser, provider, projects


def dynamic(browser, redirect=REDIRECT, **extra):
    response = browser.post("/oauth/register", json={"client_name": "Paper assistant",
                                                     "redirect_uris": [redirect], **extra})
    assert response.status_code == 201, response.text
    assert "client_secret" not in response.json()
    return response.json()["client_id"]


def auth_params(browser, client_id, redirect=REDIRECT, **extra):
    return extra | {"client_id": client_id, "redirect_uri": redirect, "response_type": "code",
            "state": "assistant-state", "code_challenge_method": "S256", "resource": str(browser.base_url) + "/mcp",
            "code_challenge": create_s256_code_challenge(VERIFIER)}


def authorize(browser, provider, client_id, redirect=REDIRECT, **extra):
    """Consent and sign in, and return what the server sends back to the assistant's redirect."""
    response = browser.get("/oauth/authorize", params=auth_params(browser, client_id, redirect, **extra))
    assert response.status_code == 200, response.text
    assert urlsplit(redirect).netloc in response.text
    assert browser.post("/oauth/authorize", data={"csrf": "wrong"}).status_code == 403
    upstream = browser.post("/oauth/authorize", data={"csrf": csrf_from(response)})
    assert upstream.status_code == 303, upstream.text
    provider.authorization = parse_qs(urlsplit(upstream.headers["location"]).query)
    assert "offline_access" in provider.authorization["scope"][0].split()
    response = browser.get("/oauth/callback", params={"state": provider.authorization["state"][0],
                                                      "code": "sample-code"})
    assert response.status_code == 303, response.text
    target = urlsplit(response.headers["location"])
    assert target.netloc == urlsplit(redirect).netloc and target.path == urlsplit(redirect).path
    args = parse_qs(target.query)
    assert args["state"] == ["assistant-state"]
    return args


def get_code(browser, provider, client_id, redirect=REDIRECT, **extra):
    return authorize(browser, provider, client_id, redirect, **extra)["code"][0]


def exchange(browser, client_id, code, redirect=REDIRECT, **extra):
    return browser.post("/oauth/token", data={"client_id": client_id, "grant_type": "authorization_code",
                      "redirect_uri": redirect, "code_verifier": VERIFIER, "code": code} | extra)


def rotate(browser, client_id, refresh_token):
    return browser.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                              "refresh_token": refresh_token})


def mcp(browser, token, project, **extra):
    headers = {"Accept": "application/json, text/event-stream"} | extra
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return browser.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                         "params": {"name": "get_project_state", "arguments": {"project": project}}})


def output(response):
    assert response.status_code == 200, response.text
    return json.loads(response.json()["result"]["content"][0]["text"])


def test_dynamic_sign_in_refresh_isolation_and_replay(connector, database):
    browser, provider, (kites, robots) = connector
    denied = mcp(browser, None, kites)
    assert denied.status_code == 401
    metadata_url = denied.headers["www-authenticate"].split('"')[1]
    metadata = browser.get(metadata_url).json()
    assert metadata["resource"] == f"{browser.base_url}/mcp"
    assert metadata["authorization_servers"] == [str(browser.base_url)]
    discovery = browser.get("/.well-known/oauth-authorization-server").json()
    assert discovery["code_challenge_methods_supported"] == ["S256"]
    assert discovery["client_id_metadata_document_supported"]

    provider.overrides = {"name": "Fictional Person", "email": "invented@example.invalid", "email_verified": True}
    provider.sign_in(browser, ["sample-kites"])
    client_id = dynamic(browser)
    params = auth_params(browser, client_id)
    assert browser.get("/oauth/authorize", params=params | {"code_challenge_method": "plain"}).status_code == 400
    assert browser.get("/oauth/authorize", params=params | {"redirect_uri": REDIRECT + "/"}).status_code == 400
    code = get_code(browser, provider, client_id)
    assert exchange(browser, client_id, code, code_verifier="x" * 50).status_code == 400
    assert exchange(browser, client_id, code, redirect_uri=REDIRECT + "/").status_code == 400
    assert exchange(browser, client_id, code, resource="https://another.example.invalid/mcp").status_code == 400
    tokens = exchange(browser, client_id, code).json()
    assert tokens["expires_in"] == 3600
    assert exchange(browser, client_id, code).status_code == 400
    assert output(mcp(browser, tokens["access_token"], kites))["project"] == kites
    assert "error" in output(mcp(browser, tokens["access_token"], robots, **{
        "X-Hive-Subject": "another-person", "X-Hive-Groups": '["sample-robots"]',
    }))
    other_client = dynamic(browser)
    provider.groups = ["sample-robots"]
    provider.overrides["sub"] = "another-person"
    other_code = get_code(browser, provider, other_client)
    assert exchange(browser, client_id, other_code).status_code == 400
    other = exchange(browser, other_client, other_code).json()
    assert output(mcp(browser, other["access_token"], robots))["project"] == robots
    assert "error" in output(mcp(browser, other["access_token"], kites))
    del provider.overrides["sub"]

    with psycopg.connect(database[0]) as conn:
        row = conn.execute("""SELECT subject, display_name, verified_email, groups FROM hive_app.seen_people
                              WHERE subject = 'fictional-person'""").fetchone()
        assert row == ("fictional-person", "Fictional Person", "invented@example.invalid", ["sample-kites"])
        seen_hash, refresh_hash, encrypted = conn.execute(
            "SELECT access_hash, refresh_hash, upstream_credential FROM hive_app.oauth_grants WHERE client_id = %s",
            (client_id,),
        ).fetchone()
        assert len(seen_hash) == len(refresh_hash) == 32
        assert provider.refresh_token.encode() not in encrypted

    provider.groups = []
    provider.overrides["email_verified"] = "true"
    response = rotate(browser, client_id, tokens["refresh_token"])
    assert response.status_code == 200, response.text
    after = response.json()
    assert provider.refreshes == 1 and after["refresh_token"] != tokens["refresh_token"]
    assert mcp(browser, tokens["access_token"], kites).status_code == 401
    assert "error" in output(mcp(browser, after["access_token"], kites))
    with psycopg.connect(database[0]) as conn:
        assert conn.execute("SELECT verified_email, groups FROM hive_app.seen_people WHERE subject = 'fictional-person'")\
            .fetchone() == (None, [])
    assert rotate(browser, client_id, tokens["refresh_token"]).json()["error"] == "invalid_grant"
    assert mcp(browser, after["access_token"], kites).status_code == 401
    assert rotate(browser, client_id, after["refresh_token"]).status_code == 400


LOOPBACK = "http://127.0.0.1:41234/callback"


def test_authorization_response_names_this_server(connector):
    """RFC 9207: an assistant that connects to several servers checks `iss` to tell which answered."""
    browser, provider, _ = connector
    discovery = browser.get("/.well-known/oauth-authorization-server").json()
    assert discovery["authorization_response_iss_parameter_supported"] is True
    provider.groups = ["sample-kites"]
    returned = authorize(browser, provider, dynamic(browser))
    assert returned["iss"] == [discovery["issuer"]] == [str(browser.base_url)]


@pytest.mark.parametrize(("application_type", "redirect"), [
    ("native", "http://127.0.0.1:52000/callback"), ("web", REDIRECT),
])
def test_registration_accepts_either_application_type(connector, application_type, redirect):
    """Every assistant the docs support must connect, and MCP clients state `application_type`
    when they register themselves."""
    browser, _, _ = connector
    dynamic(browser, redirect, application_type=application_type)


def test_loopback_redirects_ignore_only_the_port(connector):
    browser, provider, _ = connector
    for uri in ("http://example.invalid/callback", "http://127.0.0.1.example.invalid/callback",
                "http://user@127.0.0.1/callback", "http://127.0.0.1:99999/callback",
                "http://127.0.0.1/call back", "ftp://127.0.0.1/callback"):
        rejected = browser.post("/oauth/register", json={"client_name": "Desktop", "redirect_uris": [uri]})
        assert rejected.status_code == 400 and rejected.json()["error"] == "invalid_client_metadata", uri
    for uri in ("http://localhost:3000/callback", "http://[::1]/callback"):
        dynamic(browser, uri)
    provider.sign_in(browser, ["sample-kites"])
    client_id = dynamic(browser, "http://127.0.0.1/callback")
    for wrong in ("http://127.0.0.1:41234/other", "http://localhost:41234/callback",
                  "https://127.0.0.1:41234/callback", "http://127.0.0.1:41234/callback?x=1",
                  "http://127.0.0.1:65536/callback"):
        assert browser.get("/oauth/authorize", params=auth_params(browser, client_id, wrong)).status_code == 400, wrong
    code = get_code(browser, provider, client_id, LOOPBACK)
    assert exchange(browser, client_id, code, "http://127.0.0.1:41235/callback").status_code == 400
    assert exchange(browser, client_id, code, LOOPBACK).status_code == 200
    code = get_code(browser, provider, client_id, LOOPBACK)
    assert exchange(browser, client_id, code, "http://127.0.0.1:50000/callback").status_code == 400


@pytest.mark.parametrize("requested", ["offline_access", "openid mcp", "claudeai"])
def test_unknown_scope_is_ignored_and_mcp_is_issued(connector, requested):
    browser, provider, (kites, _) = connector
    provider.sign_in(browser, ["sample-kites"])
    client_id = dynamic(browser, scope=requested)
    code = get_code(browser, provider, client_id, scope=requested)
    tokens = exchange(browser, client_id, code).json()
    assert tokens["scope"] == "mcp"
    assert output(mcp(browser, tokens["access_token"], kites))["project"] == kites
    refreshed = browser.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                                                   "refresh_token": tokens["refresh_token"], "scope": requested})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["scope"] == "mcp"


def test_unused_dynamic_clients_are_pruned_without_touching_others(connector, database):
    browser, provider, _ = connector
    provider.sign_in(browser, ["sample-admins"])
    form = {"name": "Example connector", "redirect_uri": REDIRECT, "csrf": csrf_from(browser.get("/settings"))}
    administrator = browser.post("/settings/connector-clients", data=form)
    assert administrator.status_code == 201, administrator.text
    settings_client = re.findall(r"<code>([A-Za-z0-9]+)</code>", administrator.text)[0]
    unused, granted, fresh, stale = (dynamic(browser) for _ in range(4))
    exchange(browser, granted, get_code(browser, provider, granted))
    with psycopg.connect(database[0], autocommit=True) as conn:
        conn.execute("""UPDATE hive_app.oauth_clients SET created_at = now() - interval '25 hours'
                        WHERE client_id = ANY(%s)""", ([settings_client, unused, granted, stale],))
        conn.execute("DELETE FROM hive_app.oauth_grants")
    code = get_code(browser, provider, stale)
    assert exchange(browser, stale, code).status_code == 200
    with psycopg.connect(database[0]) as conn:
        kept = {row[0] for row in conn.execute("SELECT client_id FROM hive_app.oauth_clients")}
    assert kept & {settings_client, unused, granted, fresh, stale} == {settings_client, granted, fresh, stale}
    assert browser.get("/oauth/authorize", params=auth_params(browser, unused)).status_code == 400


def test_provider_outage_on_refresh_is_retryable_not_invalid_grant(connector):
    browser, provider, (kites, _) = connector
    provider.sign_in(browser, ["sample-kites"])
    client_id = dynamic(browser)
    tokens = exchange(browser, client_id, get_code(browser, provider, client_id)).json()
    provider.outage = True
    unavailable = rotate(browser, client_id, tokens["refresh_token"])
    assert unavailable.status_code == 503 and unavailable.json()["error"] == "temporarily_unavailable"
    provider.outage = False
    retried = rotate(browser, client_id, tokens["refresh_token"])
    assert retried.status_code == 200, retried.text
    assert output(mcp(browser, retried.json()["access_token"], kites))["project"] == kites


def test_registration_from_platform_document(connector, monkeypatch):
    browser, provider, _ = connector
    client = httpx.AsyncClient
    requests = []

    def fetch(request):
        requests.append(str(request.url))
        return httpx.Response(200, json={"client_id": DOCUMENT, "client_name": "Paper assistant",
                                         "redirect_uris": [REDIRECT]})

    def mock_client(*args, **kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        return client(*args, **kwargs, transport=httpx.MockTransport(fetch))

    monkeypatch.setattr("hive.app.connector_http.AsyncClient", mock_client)
    assert browser.get("/oauth/authorize", params=auth_params(browser, DOCUMENT + "?anything")).status_code == 400
    assert requests == []
    code = get_code(browser, provider, DOCUMENT)
    response = exchange(browser, DOCUMENT, code)
    assert response.status_code == 200, response.text
    assert requests == [DOCUMENT]


def test_registration_by_admin_and_provider_refusal(connector):
    browser, provider, _ = connector
    settings_path = "/settings/connector-clients"
    form = {"name": "Example connector", "redirect_uri": REDIRECT, "csrf": "invalid"}
    provider.sign_in(browser, ["sample-kites"])
    assert browser.post(settings_path, data=form).status_code == 404
    browser.cookies.clear()
    provider.sign_in(browser, ["sample-admins"])
    assert browser.post(settings_path, data=form).status_code == 403
    form["csrf"] = csrf_from(browser.get("/settings"))
    response = browser.post(settings_path, data=form)
    assert response.status_code == 201, response.text
    client_id, secret = re.findall(r"<code>([A-Za-z0-9]+)</code>", response.text)
    assert secret not in browser.get("/settings").text
    code = get_code(browser, provider, client_id)
    assert exchange(browser, client_id, code).json()["error"] == "invalid_client"
    response = exchange(browser, client_id, code, client_secret=secret)
    assert response.status_code == 200, response.text
    provider.refresh_allowed = False
    denied = browser.post("/oauth/token", data={"grant_type": "refresh_token", "client_id": client_id,
                          "client_secret": secret, "refresh_token": response.json()["refresh_token"]})
    assert denied.status_code == 400 and denied.json()["error"] == "invalid_grant"
