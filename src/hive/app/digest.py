"""Counts-only review email. The scheduler is separate from the HTTP and MCP services."""

import logging
import smtplib
import ssl
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime, make_msgid
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from itsdangerous import BadData, URLSafeSerializer
from psycopg.rows import DictRow
from psycopg.types.json import Jsonb

from .config import Settings, mailbox, timezone
from .db import Identity, Store
from .review import Review

LOG = logging.getLogger(__name__)
MAIL_OFF = "Email digest is off: no mail settings"
DAY = timedelta(days=1)
ASSISTANTS = {
    "claude": "https://claude.ai/new",
    "chatgpt": "https://chatgpt.com/",
    "grok": "https://grok.com/",
}


@dataclass(frozen=True)
class Preferences:
    enabled: bool = True
    hour: int = 8
    zone: str = ""
    pause_until: str = ""

    def local_now(self, now: datetime, default_zone: str) -> datetime:
        return now.astimezone(timezone(self.zone or default_zone))

    def due(self, local: datetime) -> bool:
        return (self.enabled and local.weekday() < 5 and local.hour == self.hour
                and (not self.pause_until or local.date() >= date.fromisoformat(self.pause_until)))


def utc_now() -> datetime:
    return datetime.now(UTC)


def working_days_before(local: datetime, days: int) -> datetime:
    cutoff = local
    for _ in range(days):
        cutoff -= DAY
        while cutoff.weekday() >= 5:
            cutoff -= DAY
    return cutoff


def overdue(oldest: datetime, local: datetime) -> bool:
    return oldest < working_days_before(local, 3).astimezone(UTC)


def assistant_link(platform: str | None, metadata: dict | None, origin: str) -> tuple[str, str]:
    if platform in ASSISTANTS:
        return "Open your assistant", ASSISTANTS[platform]
    hosts = {"claude.ai": "claude", "chatgpt.com": "chatgpt", "chat.openai.com": "chatgpt",
             "grok.com": "grok"}
    # OAuth records an opaque client ID. Use fixed vendor links, never a client-supplied URL.
    matches = {hosts.get(urlsplit(uri).hostname or "")
               for uri in (metadata or {}).get("redirect_uris", [])}
    if len(matches) == 1 and (known := matches.pop()):
        return "Open your assistant", ASSISTANTS[known]
    return "Find your assistant", f"{origin}/notes/delivery"


def elapsed(seconds: int | None) -> str:
    if seconds is None:
        return "none"
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        value = seconds // size
        if value:
            return f"{value} {unit}{'s' if value != 1 else ''}"
    return "less than a minute"


def deliver(settings: Settings, message: EmailMessage) -> None:
    context = ssl.create_default_context()
    client: smtplib.SMTP
    if settings.smtp_tls == "implicit":
        client = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port or 0,
                                  timeout=15, context=context)
    else:
        client = smtplib.SMTP(settings.smtp_host, settings.smtp_port or 0, timeout=15)
    try:
        if settings.smtp_tls == "starttls":
            client.starttls(context=context)
        password = settings.smtp_password
        assert password is not None  # Settings requires credentials when SMTP is enabled.
        client.login(settings.smtp_username, password.get_secret_value())
        client.send_message(message)
    finally:
        client.close()


class Digests:
    def __init__(self, settings: Settings, store: Store):
        self.settings = settings
        self.store = store
        self.origin = settings.public_origin
        secret = settings.session_secret.get_secret_value()
        self.tokens = URLSafeSerializer(secret, salt="hive-digest-unsubscribe")
        self.review = Review(store, secret, f"{self.origin}/notes")

    def person(self, user: Identity) -> DictRow | None:
        with self.store.auth_transaction() as conn:
            return conn.execute("""SELECT subject, verified_email, digest_settings, unsubscribe_id
                FROM hive_app.seen_people WHERE subject=%s""", (user.subject,)).fetchone()

    def save(self, user: Identity, prefs: Preferences) -> None:
        with self.store.auth_transaction() as conn:
            conn.execute("UPDATE hive_app.seen_people SET digest_settings=%s WHERE subject=%s",
                         (Jsonb(asdict(prefs)), user.subject))

    def unsubscribe_id(self, code: str) -> UUID | None:
        if len(code) > 256:
            return None
        try:
            value = self.tokens.loads(code)
            return UUID(value) if isinstance(value, str) else None
        except (BadData, ValueError):
            return None

    def unsubscribe(self, key: UUID) -> None:
        with self.store.auth_transaction() as conn:
            conn.execute("""UPDATE hive_app.seen_people SET digest_settings=
                digest_settings || '{"enabled": false}'::jsonb WHERE unsubscribe_id=%s""", (key,))

    def start(self) -> None:
        if not self.settings.smtp_host:
            return
        with self.store.auth_transaction() as conn:
            conn.execute("""INSERT INTO hive_app.digest_scheduler (last_run_at) VALUES (%s)
                ON CONFLICT (singleton) DO NOTHING""", (utc_now(),))

    def alarm(self) -> bool:
        if not self.settings.smtp_host:
            return False
        with self.store.auth_transaction() as conn:
            row = conn.execute("SELECT last_run_at FROM hive_app.digest_scheduler").fetchone()
        return row is not None and utc_now() - row["last_run_at"] >= DAY

    def _message(self, person: DictRow, subject: str, body: str) -> EmailMessage:
        code = self.tokens.dumps(str(person["unsubscribe_id"]))
        url = f"{self.origin}/email/unsubscribe/{code}"
        # RFC 2369 forbids encoded words in List-Unsubscribe, and the signed URL cannot be folded.
        # Python would otherwise RFC 2047-encode it past 78 characters; 998 is the SMTP line limit.
        message = EmailMessage(policy=SMTP.clone(max_line_length=998))
        message["From"] = mailbox(self.settings.smtp_from)
        message["To"] = mailbox(person["verified_email"])
        message["Subject"] = subject
        message["Date"] = format_datetime(utc_now())
        message["Message-ID"] = make_msgid(domain=mailbox(self.settings.smtp_from).domain)
        message["List-Unsubscribe"] = f"<{url}>"
        message["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
        message.set_content(body + "\n\nChange the time, pause, or stop in Notes > Your daily email, "
                            f"or unsubscribe: {url}\n")
        return message

    def test(self, user: Identity) -> None:
        if not self.settings.smtp_host:
            raise ValueError(MAIL_OFF)
        person = self.person(user)
        if not person or not person["verified_email"]:
            raise ValueError("Sign in with a verified email address to send a test.")
        message = self._message(person, "Hive: Test digest",
                                "This is a test from Hive Settings. It contains no review data.\n\n"
                                f"See the list in Hive: {self.review.notes_link}")
        try:
            deliver(self.settings, message)
        except ValueError:
            # Do not return a relay configuration or encoding error to the browser.
            raise OSError("Invalid SMTP configuration") from None

    def _claim(self, user: Identity, now: datetime) -> tuple[date, EmailMessage] | None:
        with self.store.scope(user) as conn:
            # Lock the person's settings and verified identity until the claim commits. An opt-out
            # that wins this lock prevents the claim; an email already claimed may be in flight.
            person = conn.execute("""SELECT p.*, o.metadata FROM hive_app.seen_people p
                LEFT JOIN hive_app.oauth_clients o ON o.client_id=p.last_pull_platform
                WHERE p.subject=%s FOR UPDATE OF p""", (user.subject,)).fetchone()
            if (not person or not person["verified_email"] or tuple(person["groups"]) != user.groups
                    or now - person["groups_read_at"] > 30 * DAY):
                return None
            prefs = Preferences(**person["digest_settings"])
            local = prefs.local_now(now, self.settings.digest_timezone)
            day = local.date()
            if not prefs.due(local):
                return None
            log = conn.execute("""SELECT max(sent_at) AS previous,
                coalesce(bool_or(local_day=%s), false) AS claimed FROM hive_app.digest_log
                WHERE subject=%s""", (day, user.subject)).fetchall()[0]
            if log["claimed"]:
                return None
            previous = log["previous"]
            last_pull = person["last_pull_at"]
            since = max(filter(None, (previous, working_days_before(
                local.replace(hour=prefs.hour, minute=0, second=0, microsecond=0), 1,
            )))).astimezone(local.tzinfo)
            missed = not last_pull or last_pull < since
            result = self.review.digest_summary(conn, user, now, previous)
            if result is None:
                return None
            summary, oldest = result
            late = overdue(oldest, local)
            if not (missed or late):
                return None
            # Do not start a delivery after the sending hour, even if queue evaluation took a while.
            current = prefs.local_now(utc_now(), self.settings.digest_timezone)
            if current.date() != day or not prefs.due(current):
                return None
            message = self._review_message(person, summary, late, previous, since)
            claimed = conn.execute("""INSERT INTO hive_app.digest_log (subject, local_day, claimed_at)
                VALUES (%s,%s,%s) ON CONFLICT DO NOTHING RETURNING subject""",
                                   (user.subject, day, current)).fetchone()
            return (day, message) if claimed else None

    def _review_message(self, person: DictRow, data: dict[str, Any], late: bool,
                        previous: datetime | None, since: datetime) -> EmailMessage:
        waiting = data["waiting"]
        oldest = elapsed(data["oldest_age"])
        subject = (f"Hive: {waiting} decision{'s' if waiting != 1 else ''} "
                   f"wait{'s' if waiting == 1 else ''} for you (oldest {oldest})")
        if late:
            why = "A card has waited more than 3 working days."
        else:
            why = f"Your assistant has not checked Hive since {since.strftime('%a %d %b %H:%M')}."
        clarification = data["waiting_for_clarification"]
        label, link = assistant_link(person["last_pull_platform"], person["metadata"], self.origin)
        lines = [why, "", f"Waiting: {waiting} (oldest {oldest}, level {data['oldest_level']})", "",
                 "By level:"]
        lines.extend(f"  Level {r['level']}: {r['waiting']} (oldest: {elapsed(r['oldest_age'])})"
                     for r in data["by_level"])
        lines.extend(["", "By group:"])
        lines.extend(f"  {name}: {count}" for name, count in data["by_group"].items())
        lines.extend(["", (f"Waiting for clarification: {clarification['count']} "
                       f"(oldest request: {elapsed(clarification['oldest_age'])})"),
                      f"Waiting at other levels: {data['other_levels']}", "", "By project:"])
        lines.extend(f"  {name}: {count}" for name, count in data["by_project"])
        period = "since the last digest" if previous else "in the last 24 hours"
        lines.extend(["", (f"Decisions recorded under your name {period}: "
                       f"{data['decided_since_last_digest']}"), "",
                      f"{label}: {link}", f"See the list in Hive: {self.review.notes_link}"])
        return self._message(person, subject, "\n".join(lines))

    def run(self) -> tuple[int, int]:
        """Return sent and failed counts. Never log addresses or SMTP replies."""
        if not self.settings.smtp_host:
            return 0, 0
        with self.store.auth_transaction() as conn:
            conn.execute("""INSERT INTO hive_app.digest_scheduler (last_run_at) VALUES (%s)
                ON CONFLICT (singleton) DO UPDATE SET last_run_at=
                greatest(digest_scheduler.last_run_at, EXCLUDED.last_run_at)""", (utc_now(),))
            people = conn.execute("""SELECT subject, groups FROM hive_app.seen_people
                WHERE verified_email IS NOT NULL ORDER BY subject""").fetchall()
        sent = failed = 0
        for person in people:
            user = Identity(person["subject"], tuple(person["groups"]))
            try:
                claim = self._claim(user, utc_now())
                if claim is None:
                    continue
                day, message = claim
                deliver(self.settings, message)
            except (OSError, ValueError) as exc:
                # SMTP errors can echo recipient addresses and message text.
                LOG.warning("Hive digest delivery failed (%s)", type(exc).__name__)
                failed += 1
                continue
            with self.store.auth_transaction() as conn:
                conn.execute("""UPDATE hive_app.digest_log SET sent_at=%s
                    WHERE subject=%s AND local_day=%s""", (utc_now(), user.subject, day))
            sent += 1
        return sent, failed
