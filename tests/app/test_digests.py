import email.policy
import ssl
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from email.parser import BytesParser
from html import unescape
from pathlib import Path
from socketserver import StreamRequestHandler, TCPServer
from threading import Thread
from urllib.parse import urlsplit

import psycopg
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from hive.app import digest
from hive.app.cards import CardType, Draft
from hive.app.config import Settings
from hive.app.db import Identity, Store
from hive.app.digest import Digests, Preferences, overdue
from hive.app.web import build_http_app
from tests.app.test_shell import Provider, csrf_from


@pytest.fixture
def mail(tmp_path, monkeypatch):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(["openssl", "req", "-new", "-x509", "-nodes", "-newkey", "rsa:2048",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                    "-days", "1", "-out", str(cert), "-keyout", str(key)],
                   check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    messages = []
    refused = []

    class Mailbox(StreamRequestHandler):
        def handle(self):
            self.request.settimeout(5)
            self.wfile.write(b"220 localhost fixture\r\n")
            assert self.rfile.readline().startswith(b"ehlo ")
            self.wfile.write(b"250-localhost\r\n250 STARTTLS\r\n")
            assert self.rfile.readline() == b"STARTTLS\r\n"
            self.wfile.write(b"220 Begin TLS\r\n")
            with (context.wrap_socket(self.request, server_side=True) as secured,
                  secured.makefile("rb") as reader, secured.makefile("wb", buffering=0) as writer):
                authenticated = False
                while line := reader.readline():
                    authenticated = self.command(reader, writer, line, authenticated)

        def command(self, reader, writer, line, authenticated):
            command = line.split(None, 1)[0].upper()
            if command == b"EHLO":
                writer.write(b"250-localhost\r\n250 AUTH PLAIN\r\n")
            elif line == b"AUTH PLAIN AGZpeHR1cmUAZml4dHVyZQ==\r\n":
                writer.write(b"235 Authenticated\r\n")
                authenticated = True
            elif not authenticated:
                writer.write(b"530 Authentication required\r\n")
            elif command == b"DATA":
                writer.write(b"354 Enter message\r\n")
                content = bytearray()
                while (part := reader.readline()) not in (b".\r\n", b""):
                    content.extend(part.removeprefix(b".") if part.startswith(b"..") else part)
                if refused:
                    writer.write(b"554 Fixture rejection\r\n")
                else:
                    messages.append(BytesParser(policy=email.policy.default).parsebytes(content))
                    writer.write(b"250 Accepted\r\n")
            else:
                writer.write(b"250 OK\r\n")
            return authenticated

    with TCPServer(("127.0.0.1", 0), Mailbox) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_address[1], messages, refused
        finally:
            server.shutdown()
            thread.join()


def test_installation_and_delivery_setup(settings):
    assert not settings.smtp_host
    assert Digests(settings, Store(settings.database_dsn.get_secret_value())).run() == (0, 0)
    with pytest.raises(ValidationError, match="DIGEST_TIMEZONE"):
        Settings(_env_file=None, **(settings.model_dump() | {"smtp_host": "localhost"}))
    root = Path(__file__).resolve().parents[2]
    source = (root / "src/hive/app/delivery-setup.md").read_text(encoding="utf-8")
    guide = (root / "docs/reference/hive-app.md").read_text(encoding="utf-8")
    assert guide.split("<!-- BEGIN HIVE DELIVERY SETUP -->\n")[1].split(
        "<!-- END HIVE DELIVERY SETUP -->",
    )[0] == source


def test_overdue_threshold_excludes_weekends():
    now = datetime(2026, 11, 23, 8, 15, tzinfo=UTC)  # Monday
    three_working_days_ago = now - timedelta(days=5)
    assert not overdue(three_working_days_ago, now)
    assert overdue(three_working_days_ago - timedelta(seconds=1), now)
    assert not overdue(now - timedelta(days=3, hours=1), now)


def test_app_starts_without_database_when_mail_is_configured(settings):
    settings = Settings(_env_file=None, **(settings.model_dump() | {
        "smtp_host": "localhost", "smtp_port": 587, "smtp_username": "fixture",
        "smtp_password": "fixture", "smtp_from": "hive@example.invalid", "digest_timezone": "UTC",
        "database_dsn": "postgresql://nobody:none@127.0.0.1:1/none?connect_timeout=1",
    }))
    with TestClient(build_http_app(settings)) as browser:
        assert browser.get("/healthz").status_code == 503


def test_digest_scheduler_and_web(settings, database, mail, monkeypatch):
    port, messages, refused = mail
    settings = Settings(_env_file=None, **(settings.model_dump() | {
        "smtp_host": "localhost", "smtp_port": port, "smtp_username": "fixture",
        "smtp_password": "fixture", "smtp_from": "hive@example.invalid", "digest_timezone": "UTC",
    }))
    store = Store(database[1], settings.admin_group)
    digests = Digests(settings, store)
    now = datetime(2026, 11, 23, 8, 15, tzinfo=UTC)  # Monday
    monkeypatch.setattr(digest, "utc_now", lambda: now)
    admin = Identity("fixture-owner", (settings.admin_group, "kites"))
    reviewer = Identity("fixture-reviewer", (settings.admin_group, "kites"),
                        "Invented reviewer name", "reviewer@example.invalid")
    different = Identity("other-person", ("kites",), verified_email="other@example.invalid")
    unverified = Identity("not-verified", reviewer.groups)
    inaccessible = Identity("no-project", (settings.admin_group,), verified_email="no-project@example.invalid")
    for user in (reviewer, different, unverified, inaccessible):
        store.see_proxy_person(user)
    private = "plum-robots"
    for slug, name, group in (("cobalt-kites", "Cobalt Kites", "kites"), (private, "Plum Robots", "robots")):
        store.add_project(admin, slug=slug, name=name, hive_name="Paper Insects", sign_in_group=group)
        store.file_draft(Identity("author", (group,)), Draft(
            slug, CardType.MEMORY, "Invented private title", "Invented private summary", ("insects",),
            None, (), None, "Invented private body",), "Invented original words", display_author="Invented author")
    with psycopg.connect(database[0]) as conn:
        conn.execute("UPDATE hive_app.cards SET level_since=%s", (now - timedelta(days=1),))
        conn.execute("UPDATE hive_app.seen_people SET groups_read_at=%s", (now,))
        conn.execute("""UPDATE hive_app.seen_people SET last_pull_at=%s, last_pull_platform='grok'
                        WHERE subject=%s""", (datetime(2026, 11, 20, 8, 30, tzinfo=UTC), reviewer.subject))

    assert not digests.alarm()  # Mail is configured but the app has not started yet.
    with TestClient(build_http_app(settings)):
        pass
    assert not digests.alarm()  # A new installation has 24 hours before its first warning.
    now += timedelta(days=1)
    assert digests.alarm()
    now -= timedelta(days=1)
    assert digests.run() == (0, 0)  # A weekday 08:30 assistant check on Friday suppresses the first digest.
    with psycopg.connect(database[0]) as conn:
        conn.execute("""UPDATE hive_app.seen_people SET last_pull_at=NULL, last_pull_platform=NULL
                        WHERE subject=%s""", (reviewer.subject,))
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(lambda _: digests.run(), range(2))) == [(0, 0), (1, 0)]
    assert not digests.alarm()
    [first] = messages
    assert first["To"] == "reviewer@example.invalid"
    assert first["Subject"] == "Hive: 1 decision waits for you (oldest 1 day)"
    content = first.get_content()
    for expected in ("Waiting: 1", "Level 1: 1", "Cobalt Kites: 1", "Waiting for clarification: 0",
                     "Decisions recorded under your name in the last 24 hours: 0",
                     "Your assistant has not checked Hive since Fri 20 Nov 08:00."):
        assert expected in content
    for private_text in ("Plum Robots", "Invented", "fixture-reviewer", "cobalt-kites"):
        assert private_text not in content
    assert first["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    # RFC 2369: a mail client reads this header as received and does not decode RFC 2047 words.
    wire = dict(first.raw_items())["List-Unsubscribe"]
    assert wire == str(first["List-Unsubscribe"]) and wire.startswith("<https://") and wire.endswith(">")
    unsubscribe_path = urlsplit(str(first["List-Unsubscribe"])[1:-1]).path
    assert unsubscribe_path in content
    assert digests.run() == (0, 0)

    now += timedelta(days=1)
    with psycopg.connect(database[0]) as conn:
        conn.execute("""UPDATE hive_app.seen_people SET last_pull_at=%s, last_pull_platform='claude'
                        WHERE subject=%s""", (now - timedelta(minutes=15), reviewer.subject))
    assert digests.run() == (0, 0)  # The assistant reached this reviewer after Monday's digest.
    now += timedelta(days=1)
    with psycopg.connect(database[0]) as conn:
        # A Tuesday pull still suppresses mail unless a task is overdue at its current level.
        conn.execute("UPDATE hive_app.cards SET level_since=%s", (now - timedelta(days=6),))
    assert digests.run() == (1, 0)
    assert "A card has waited more than 3 working days." in messages[-1].get_content()
    assert "https://claude.ai/new" in messages[-1].get_content()
    assert "Decisions recorded under your name since the last digest: 0" in messages[-1].get_content()

    now += timedelta(days=1)
    digests.save(reviewer, Preferences(True, 9, "Europe/Paris", "2026-11-27"))
    assert digests.run() == (0, 0)  # In local sending hour but paused.
    digests.save(reviewer, Preferences(True, 8, "Europe/Paris"))
    assert digests.run() == (0, 0)  # Past the local sending hour.
    now += timedelta(days=2)
    digests.save(reviewer, Preferences())
    assert digests.run() == (0, 0)  # Weekend.
    now += timedelta(days=2)
    refused.append(True)
    assert digests.run() == (0, 1)
    assert digests.run() == (0, 0)  # An ambiguous attempt must not repeat that day.
    refused.clear()
    with psycopg.connect(database[0]) as conn:
        assert conn.execute("SELECT count(*), count(sent_at) FROM hive_app.digest_log").fetchone() == (3, 2)
    now += timedelta(days=1)
    assert digests.alarm()
    provider = Provider(settings, monkeypatch)
    provider.overrides.update(email="reviewer@example.invalid", email_verified=True, sub=reviewer.subject)
    with TestClient(build_http_app(settings), base_url=settings.public_origin,
                    follow_redirects=False) as browser:
        assert browser.get(unsubscribe_path).status_code == 200
        assert digests.person(reviewer)["digest_settings"]["enabled"]  # Safe for link scanners.
        assert browser.post(unsubscribe_path + "x", data={"List-Unsubscribe": "One-Click"}).status_code == 404
        assert browser.post(unsubscribe_path, data={"List-Unsubscribe": "One-Click"}).status_code == 200
        assert digests.run() == (0, 0)
        assert not digests.person(reviewer)["digest_settings"]["enabled"]
        assert browser.get("/notes").status_code == 303
        provider.groups = list(reviewer.groups)
        assert provider.visit(browser, provider.start(browser)).headers["location"] == "/notes"
        notes = browser.get("/notes")
        assert "Your daily email" in notes.text and "Get your Hive tasks every morning" in notes.text
        csrf = csrf_from(notes)
        prefs = {"csrf": csrf, "enabled": "true", "hour": "9", "zone": "Europe/Paris", "pause_until": ""}
        assert browser.post("/notes/email", data=prefs | {"csrf": "wrong"}).status_code == 403
        assert browser.post("/notes/email", data=prefs | {"zone": "Not/AZone"}).status_code == 422
        assert browser.post("/notes/email", data=prefs).headers["location"] == "/notes#daily-email"
        assert digests.person(reviewer)["digest_settings"]["enabled"]
        assert "Allow for all scheduled runs" in unescape(browser.get("/notes/delivery").text)
        assert browser.post("/settings/email/test", data={"csrf": "wrong"}).status_code == 403
        test_mail = browser.post("/settings/email/test", data={"csrf": csrf, "email": "not-me@example.invalid"})
        assert test_mail.status_code == 200
        assert messages[-1]["To"] == reviewer.verified_email
        assert messages[-1]["Subject"] == "Hive: Test digest"
        assert "Cobalt Kites" not in messages[-1].get_content()
        assert "has not run in the past 24 hours" not in browser.get("/overview").text
        now += timedelta(days=1)
        assert "has not run in the past 24 hours" in browser.get("/overview").text
    with TestClient(build_http_app(settings), base_url=settings.public_origin,
                    follow_redirects=False) as other:
        provider.overrides.pop("email")
        provider.sign_in(other, ["kites"])
        assert other.get("/overview").status_code == 200
        assert "has not run in the past 24 hours" not in other.get("/overview").text


def test_old_digest_does_not_hide_a_missed_check(settings, database, mail, monkeypatch):
    port, messages, _ = mail
    settings = Settings(_env_file=None, **(settings.model_dump() | {
        "smtp_host": "localhost", "smtp_port": port, "smtp_username": "fixture",
        "smtp_password": "fixture", "smtp_from": "hive@example.invalid", "digest_timezone": "UTC",
    }))
    store = Store(database[1], settings.admin_group)
    now = datetime(2026, 11, 23, 8, 15, tzinfo=UTC)  # Monday
    monkeypatch.setattr(digest, "utc_now", lambda: now)
    reviewer = Identity("late-reviewer", (settings.admin_group, "teal"), None, "late@example.invalid")
    store.see_proxy_person(reviewer)
    store.add_project(Identity("fixture-owner", (settings.admin_group,)), slug="teal-kites",
                      name="Teal Kites", hive_name="Paper Insects", sign_in_group="teal")
    store.file_draft(Identity("author", ("teal",)), Draft(
        "teal-kites", CardType.MEMORY, "Invented title", "Invented summary", ("insects",),
        None, (), None, "Invented body"), "Invented words", display_author="Invented author")
    with psycopg.connect(database[0]) as conn:
        conn.execute("UPDATE hive_app.cards SET level_since=%s", (now - timedelta(days=1),))
        conn.execute("UPDATE hive_app.seen_people SET groups_read_at=%s", (now,))
        conn.execute("""UPDATE hive_app.seen_people SET last_pull_at=%s, last_pull_platform='grok'
                        WHERE subject=%s""", (datetime(2026, 11, 20, 7, 30, tzinfo=UTC), reviewer.subject))
        conn.execute("""INSERT INTO hive_app.digest_log (subject, local_day, claimed_at, sent_at)
                        VALUES (%s, '2026-11-02', %s, %s)""",
                     (reviewer.subject, datetime(2026, 11, 2, 8, 0, tzinfo=UTC),
                      datetime(2026, 11, 2, 8, 0, tzinfo=UTC)))
    Digests(settings, store).run()
    [message] = [m for m in messages if m["To"] == "late@example.invalid"]
    assert "Your assistant has not checked Hive since Fri 20 Nov 08:00." in message.get_content()
