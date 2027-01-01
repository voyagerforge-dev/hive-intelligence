import base64
import hashlib
import re
import time
from urllib.parse import parse_qs, urlsplit

import httpx2
import psycopg
import pytest
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import RSAKey

from hive.app.db import Identity, Store
from hive.app.oidc import SignIn
from hive.app.web import build_http_app


class Provider:
    """An invented OIDC provider at the HTTP boundary, using real signed ID tokens."""

    def __init__(self, settings, monkeypatch):
        self.settings = settings
        self.key = RSAKey.generate_key(2048, parameters={"kid": "fixture"})
        self.groups = []
        self.overrides = {}
        self.exchanges = 0
        self.refreshes = 0
        self.refresh_token = "fixture-upstream-refresh"
        self.refresh_allowed = True
        self.outage = False
        self.authorization = {}
        self.discovery_issuer = settings.oidc_issuer
        original = SignIn.__init__

        def with_test_transport(signin, settings):
            original(signin, settings)
            signin.client.client_kwargs["transport"] = httpx2.MockTransport(self.respond)

        monkeypatch.setattr(SignIn, "__init__", with_test_transport)

    def respond(self, request):
        issuer = self.settings.oidc_issuer
        if request.url.path.endswith("/.well-known/openid-configuration"):
            return httpx2.Response(200, json={"issuer": self.discovery_issuer,
                                             "authorization_endpoint": issuer + "/authorize",
                                             "token_endpoint": issuer + "/token",
                                             "jwks_uri": issuer + "/jwks"})
        if request.url.path.endswith("/jwks"):
            return httpx2.Response(200, json={"keys": [self.key.as_dict(private=False)]})
        assert request.url.path.endswith("/token")
        if self.outage:
            raise httpx2.ConnectError("provider unreachable", request=request)
        self.exchanges += 1
        form = parse_qs(request.content.decode())
        assert request.headers["authorization"].startswith("Basic ")
        now = int(time.time())
        claims = {"iss": issuer, "sub": "fictional-person", "aud": self.settings.oidc_client_id,
                  "exp": now + 120, "iat": now, "teams": self.groups}
        tokens = {"access_token": "not-used", "token_type": "Bearer"}
        if form["grant_type"] == ["refresh_token"]:
            if not self.refresh_allowed or form["refresh_token"] != [self.refresh_token]:
                return httpx2.Response(400, json={"error": "invalid_grant"})
            self.refreshes += 1
            self.refresh_token = f"fixture-upstream-refresh-{self.refreshes}"
            tokens["refresh_token"] = self.refresh_token
        else:
            assert form["grant_type"] == ["authorization_code"]
            assert form["code"] == ["sample-code"]
            assert form["redirect_uri"] == self.authorization["redirect_uri"]
            digest = hashlib.sha256(form["code_verifier"][0].encode()).digest()
            assert [base64.urlsafe_b64encode(digest).decode().rstrip("=")] == self.authorization[
                "code_challenge"
            ]
            claims["nonce"] = self.authorization["nonce"][0]
            if "offline_access" in self.authorization["scope"][0].split():
                tokens["refresh_token"] = self.refresh_token
        tokens["id_token"] = jwt.encode({"alg": "RS256", "kid": "fixture"}, claims | self.overrides, self.key)
        return httpx2.Response(200, json=tokens)

    def start(self, browser):
        response = browser.get("/auth/sign-in")
        assert response.status_code == 302
        assert "secure" in response.headers["set-cookie"].lower()
        assert "httponly" in response.headers["set-cookie"].lower()
        target = urlsplit(response.headers["location"])
        assert target.path.endswith("/authorize")
        self.authorization = parse_qs(target.query)
        assert self.authorization["response_type"] == ["code"]
        assert self.authorization["code_challenge_method"] == ["S256"]
        assert set(self.authorization["scope"][0].split()) == {"openid", "profile", "email"}
        return self.authorization["state"][0]

    def visit(self, browser, state):
        return browser.get("/auth/callback", params={"state": state, "code": "sample-code"})

    def sign_in(self, browser, groups):
        self.groups = groups
        response = self.visit(browser, self.start(browser))
        assert response.status_code == 303, response.text
        assert response.headers["location"] == "/knowledge"


@pytest.fixture
def provider(settings, monkeypatch):
    return Provider(settings, monkeypatch)


@pytest.fixture
def browser(settings, provider):
    with TestClient(build_http_app(settings), base_url=settings.public_origin,
                    follow_redirects=False) as client:
        yield client


def csrf_from(response):
    return re.search(r'name="csrf" value="([^"]+)"', response.text)[1]


def test_requires_sign_in_and_shows_all_empty_sections(browser, provider):
    assert browser.get("/healthz").json() == {"ok": True}
    assert browser.get("/knowledge").headers["location"] == "/login"
    assert browser.get("/settings").headers["location"] == "/login"
    assert "Continue with single sign-on" in browser.get("/login").text
    provider.sign_in(browser, [])
    sections = {"Knowledge": "Cards are not set up", "Ask": "Search is not set up",
                "Sources": "No sources yet"}
    for label, message in sections.items():
        page = browser.get(f"/{label.lower()}")
        assert page.status_code == 200
        assert f"<h1>{label}</h1>" in page.text
        assert f'id="empty-title">{message}</h2>' in page.text
        for section in (*sections, "Notes", "Overview"):
            assert f'href="/{section.lower()}"' in page.text
        assert "No projects assigned" in page.text
        assert page.headers["Cache-Control"] == "no-store"
    assert "No notes are waiting in this view." in browser.get("/notes").text
    assert "No review activity by level yet." in browser.get("/overview").text
    assert browser.get("/settings").status_code == 404
    assert browser.get("/static/inter-latin.woff2").content.startswith(b"wOF2")
    cookie = browser.cookies.get("__Host-hive")
    assert browser.post("/auth/sign-out", data={"csrf": "wrong"}).status_code == 403
    assert browser.post("/auth/sign-out", data={"csrf": csrf_from(page)}).status_code == 303
    browser.cookies.set("__Host-hive", cookie)
    assert browser.get("/knowledge").headers["location"] == "/login"


@pytest.mark.parametrize("claims", [{"iss": "https://wrong.example.invalid"}, {"aud": "wrong"},
                                   {"nonce": "wrong"}, {"exp": 42}, {"teams": "not-a-list"}])
def test_rejects_invalid_oidc_claims(browser, provider, claims):
    provider.overrides = claims
    response = provider.visit(browser, provider.start(browser))
    assert response.status_code == 400
    assert "Sign-in failed" in response.text
    assert browser.get("/knowledge").headers["location"] == "/login"


def test_rejects_mismatched_state_without_exchanging_code(browser, provider):
    state = provider.start(browser)
    assert provider.visit(browser, state + "wrong").status_code == 400
    assert provider.exchanges == 0


def test_refuses_mismatched_discovery_issuer(browser, provider):
    provider.discovery_issuer = "https://wrong.example.invalid"
    assert browser.get("/auth/sign-in").status_code == 502
    assert provider.exchanges == 0


def test_project_settings_and_isolation(browser, provider, database):
    provider.sign_in(browser, ["sample-admins"])
    form = {"csrf": csrf_from(browser.get("/settings")), "slug": "cobalt-kites",
            "name": "Cobalt Kites", "hive_name": "Paper Insects", "sign_in_group": "sample-kites"}
    assert browser.post("/settings/projects", data=form | {"csrf": "wrong"}).status_code == 403
    assert browser.post("/settings/projects", data=form).status_code == 303
    assert browser.post("/settings/projects", data=form).status_code == 409
    other = {"slug": "plum-robots", "name": "Plum Robots", "hive_name": "Tin Creatures",
             "sign_in_group": "sample-robots"}
    assert browser.post("/settings/projects", data=form | other).status_code == 303
    settings_page = browser.get("/settings").text
    assert "Plum Robots" in settings_page and "sample-kites" in settings_page
    assert browser.get("/projects/plum-robots/knowledge").status_code == 404

    owner, runtime = database
    with psycopg.connect(owner) as conn:
        conn.execute("INSERT INTO hive_app.cards VALUES "
                     "('cobalt-kites', 'kite-1', 'Cobalt fold', 'fold twice'), "
                     "('plum-robots', 'robot-1', 'Plum hinge', 'fold at hinge')")

    browser.cookies.clear()
    provider.sign_in(browser, ["sample-kites"])
    assert browser.get("/settings").status_code == 404
    assert browser.post("/settings/projects", data=form).status_code == 404
    shelf = browser.get("/projects/cobalt-kites/knowledge")
    assert shelf.status_code == 200 and "Cobalt Kites" in shelf.text
    assert "Plum Robots" not in shelf.text and "Tin Creatures" not in shelf.text
    for section in ("knowledge", "ask", "notes", "sources", "overview"):
        assert browser.get(f"/projects/plum-robots/{section}").status_code == 404
    workspace = browser.get("/knowledge", params={"project": "cobalt-kites"})
    assert workspace.status_code == 200 and workspace.text == browser.get("/knowledge").text

    # Phase 0 exposes no card routes. Exercise the database paths a later page, search,
    # deep link, and count would use, without relying on a WHERE clause for authorization.
    store = Store(runtime)
    with psycopg.connect(runtime) as conn:
        assert conn.execute("SELECT count(*) FROM hive_app.cards").fetchone() == (0,)
    with store.scope(Identity("fictional-person", ("sample-kites",))) as conn:
        visible = conn.execute("SELECT title FROM hive_app.cards").fetchall()
        assert visible == [{"title": "Cobalt fold"}]
        matches = conn.execute("SELECT id FROM hive_app.cards WHERE body ILIKE %s",
                               ("%fold%",)).fetchall()
        assert matches == [{"id": "kite-1"}]
        for slug, card_id, found in (("cobalt-kites", "kite-1", True),
                                     ("plum-robots", "robot-1", False)):
            row = conn.execute("SELECT body FROM hive_app.cards WHERE project_slug=%s AND id=%s",
                               (slug, card_id)).fetchone()
            assert bool(row) is found
        assert conn.execute("SELECT project_slug, count(*) FROM hive_app.cards GROUP BY 1"
                            ).fetchall() == [{"project_slug": "cobalt-kites", "count": 1}]
    with store.scope(Identity("fictional-admin", ("sample-admins",)), manage=True) as conn:
        assert conn.execute("SELECT count(*) FROM hive_app.projects").fetchone() == {"count": 2}
        assert conn.execute("SELECT count(*) FROM hive_app.cards").fetchone() == {"count": 0}


def test_health_and_project_reads_fail_closed_for_privileged_runtime(settings, database):
    owner, _ = database
    app = build_http_app(settings.model_copy(update={"database_dsn": type(settings.database_dsn)(owner)}))
    with TestClient(app, base_url=settings.public_origin) as client:
        response = client.get("/healthz")
        assert response.status_code == 503 and response.json() == {"ok": False}
    with pytest.raises(psycopg.OperationalError):
        Store(owner).projects(Identity("fictional-admin", ("sample-admins",)), manage=True)
