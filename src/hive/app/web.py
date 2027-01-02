"""Hive's signed-in shell and local Notes views."""

import csv
import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from io import StringIO
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from typing import Annotated, Any, Literal
from urllib.parse import urlencode

import anyio
import psycopg
from authlib.oauth2.rfc6749.errors import OAuth2Error
from fastapi import FastAPI, Form, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from hive.gen.records import RecordError
from hive.serve.resolver import client_of_id
from hive.serve.retrieval import may_read

from . import app_pages, browse, export, history, learn_pages, learning, request_pages
from .backup import backup_late
from .cards import STATE_LABELS, CardState
from .config import Settings, timezone
from .connector_http import ConnectorOAuth
from .corpus import app_skills, client_folders, open_app_corpus
from .db import Identity, ProjectUnavailable, Store
from .digest import MAIL_OFF, Digests, Preferences
from .mcp_app import ConnectorGate, ReviewTransport, build_mcp, connector_app
from .oidc import OIDC_FAILURES, SignIn
from .publication import Export, GitHub, Outbox, Publisher, ReviewWorker

ASSETS = Path(__file__).parent
LOG = logging.getLogger(__name__)
SECTIONS = {
    # Knowledge and Ask show these words only while the app holds no cards to read.
    "knowledge": ("Knowledge", "Browse what the Hive knows.", "Cards are not set up",
                  "This Hive App serves review only. An administrator can point it at the Hive's cards."),
    "ask": ("Ask", "Search what your assistant can use.", "Search is not set up",
            "This Hive App serves review only. An administrator can point it at the Hive's cards."),
    "learn": learn_pages.SECTION,
    "notes": ("Notes", "See what people have told their assistants.", "No notes yet",
              "Ask your assistant to draft and file a card for this project."),
    "sources": ("Sources", "See where the Hive's knowledge comes from.", "No sources yet",
                "Sources will appear here when the Hive has runs to report."),
    "overview": ("Overview", "See how the Hive is doing.", "No activity yet",
                 "A summary will appear here when the Hive has activity to report."),
}


def delivery_setup() -> tuple[str, str, str, list[tuple[str, list[str]]]]:
    # The bundled guide uses a heading, intro, quoted prompt, then one ordered list per platform.
    title, intro, prompt, *platforms = (ASSETS / "delivery-setup.md").read_text(
        encoding="utf-8",
    ).strip().split("\n\n")
    return title.removeprefix("### "), intro, prompt.removeprefix("> "), [
        (heading.removeprefix("#### "), [line.split(". ", 1)[1] for line in steps.splitlines()])
        for heading, steps in zip(platforms[::2], platforms[1::2], strict=True)
    ]


def csv_text(value: str) -> str:
    # Quoting a CSV cell does not stop a spreadsheet from treating it as a formula.
    if value.startswith(("\t", "\r", "\n")) or value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        return "'" + value
    return value


def build_http_app(settings: Settings) -> FastAPI:
    store = Store(settings.database_dsn.get_secret_value(), settings.admin_group)
    sso = SignIn(settings)
    digests = Digests(settings, store)
    setup = delivery_setup()
    secret = settings.connector_proxy_secret
    key = settings.connector_encryption_key
    oauth = ConnectorOAuth(settings, store, sso, key.get_secret_value()) if key else None
    if settings.publication_export is not None:
        # Before the corpus opens: the served folders may be the export's own.
        export.prepare(settings.publication_export)
    corpus, skills = open_app_corpus(settings), app_skills(settings)
    # Requests is a section only where client folders exist to hold recipes.
    clients_dir = corpus.clients_dir if corpus else ""
    sections = SECTIONS
    if clients_dir:
        order = list(SECTIONS.items())
        after_ask = list(SECTIONS).index("ask") + 1
        sections = dict([*order[:after_ask], ("requests", request_pages.SECTION), *order[after_ask:]])
    mcp = build_mcp(settings, store, corpus, skills) if secret or oauth else None
    interactive = build_mcp(settings, store, corpus, skills) if mcp else None
    transport = (ReviewTransport(connector_app(mcp, settings, interactive=False),
                                 connector_app(interactive, settings, interactive=True))
                 if mcp and interactive else None)
    publisher: Publisher | None = None
    export_dir = None
    if settings.publication_outbox is not None:
        publisher = Outbox(settings.publication_outbox)
    elif settings.publication_repository and settings.publication_token:
        publisher = GitHub(settings.publication_repository, settings.publication_token.get_secret_value())
    elif settings.publication_export is not None:
        publisher, export_dir = Export(), settings.publication_export
    worker = ReviewWorker(store, publisher, corpus=corpus, export_dir=export_dir)

    scheduler_started = False

    async def start_scheduler_clock() -> None:
        nonlocal scheduler_started
        if scheduler_started:
            return
        try:
            await run_in_threadpool(digests.start)
            scheduler_started = True
        except Exception as exc:  # noqa: BLE001 - the app must start while the database is away
            LOG.warning("Digest scheduler start failed (%s)", type(exc).__name__)

    async def export_now() -> None:
        # Before the first request: the served folders may be the export, which an import changed.
        try:
            await run_in_threadpool(worker.refresh_export)
        except Exception as exc:  # noqa: BLE001 - the app must start while the database is away
            LOG.warning("Export at startup failed (%s)", type(exc).__name__)

    async def release_holds() -> None:
        while True:
            await anyio.sleep(15)
            await start_scheduler_clock()
            try:
                await run_in_threadpool(worker.tick)
            except Exception as exc:  # noqa: BLE001 - one failed pass must not stop the app
                LOG.warning("Review worker pass failed (%s)", type(exc).__name__)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await start_scheduler_clock()
        await export_now()
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(release_holds)
            try:
                if mcp is not None and interactive is not None:
                    async with mcp.session_manager.run(), interactive.session_manager.run():
                        yield
                else:
                    yield
            finally:
                tasks.cancel_scope.cancel()

    app = FastAPI(title="Hive Intelligence", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    if transport is not None:
        app.router.routes.append(Route("/mcp", ConnectorGate(
            transport, store, secret.get_secret_value() if secret else None,
            verify_access=oauth.access_identity if oauth else None,
            metadata_url=oauth.metadata_url if oauth else None,
        )))
    app.add_middleware(SessionMiddleware, secret_key=settings.session_secret.get_secret_value(),
                       session_cookie="__Host-hive", https_only=True, same_site="lax",
                       max_age=settings.session_seconds)
    app.mount("/static", StaticFiles(directory=ASSETS / "static"), name="static")
    templates = Jinja2Templates(directory=ASSETS / "templates")
    templates.env.filters.update(duration=app_pages.duration, decline_label=app_pages.decline_label,
                                 contributor_key=app_pages.contributor_key,
                                 from_iso=datetime.fromisoformat)
    templates.env.globals["card_states"] = STATE_LABELS

    def page(request: Request, template: str, status: int = 200, **context: Any) -> Response:
        return templates.TemplateResponse(request, template, context, status_code=status)

    if oauth is not None:
        oauth.routes(app, lambda request, **context: page(request, "connector-consent.html", **context))

    @app.middleware("http")
    async def response_headers(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        if not request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store"
        response.headers.setdefault(
            "Content-Security-Policy", "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    @app.exception_handler(psycopg.Error)
    def unavailable(request: Request, exc: psycopg.Error) -> Response:
        LOG.warning("Hive database operation failed (%s)", type(exc).__name__)
        return page(request, "signin.html", 503, message="Hive is temporarily unavailable.")

    def identity(request: Request) -> Identity | None:
        token = request.session.get("sid")
        return store.identity(token) if token else None

    def is_admin(user: Identity) -> bool:
        return settings.admin_group in user.groups

    def csrf_matches(request: Request, csrf: str) -> bool:
        expected = request.session.get("csrf")
        return bool(expected and compare_digest(expected.encode(), csrf.encode()))

    @app.get("/healthz")
    def health() -> Response:
        try:
            store.check()
        except psycopg.Error:
            return JSONResponse({"ok": False}, status_code=503)
        return JSONResponse({"ok": True})

    @app.get("/login")
    def login(request: Request) -> Response:
        if identity(request):
            return RedirectResponse("/knowledge", status_code=303)
        return page(request, "signin.html")

    @app.get("/auth/sign-in")
    async def signin(request: Request) -> Response:
        if await run_in_threadpool(identity, request):
            return RedirectResponse("/knowledge", status_code=303)
        try:
            return await sso.begin(request)
        except OIDC_FAILURES:
            return page(request, "signin.html", 502, message="Single sign-on is unavailable.")

    @app.get("/auth/callback")
    async def callback(request: Request) -> Response:
        try:
            user = await sso.finish(request)
        except OIDC_FAILURES:
            # Do not display or log callback parameters, claims or provider errors.
            return page(request, "signin.html", 400, message="Sign-in failed. Please try again.")
        finally:
            request.session.pop("signin_started", None)
        sid = await run_in_threadpool(store.start_session, user, settings.session_seconds)
        destination = request.session.get("after_signin")
        request.session.clear()
        request.session.update(sid=sid, csrf=token_urlsafe(32))
        return RedirectResponse(destination if destination in ("/notes", "/notes/delivery") else "/knowledge",
                                status_code=303)

    @app.post("/auth/sign-out")
    def signout(request: Request, csrf: Annotated[str, Form(max_length=128)]) -> Response:
        if not csrf_matches(request, csrf):
            return Response(status_code=403)
        if sid := request.session.get("sid"):
            store.end_session(sid)
        request.session.clear()
        return RedirectResponse("/login", status_code=303)

    def shell(request: Request, user: Identity, template: str, status: int = 200,
              learn_due: int | None = None, **context: Any) -> Response:
        if learn_due is None:
            with store.scope(user) as conn:
                learn_due = learning.due_count(conn, corpus)
        return page(request, template, status, sections=sections, can_manage=is_admin(user),
                    csrf=request.session.get("csrf"), learn_due=learn_due, **context)

    def settings_page(request: Request, user: Identity, *, status: int = 200,
                      error: str = "", form: dict[str, str] | None = None,
                      approval_error: str = "", client_error: str = "",
                      client: dict[str, str] | None = None, mail_error: str = "",
                      mail_tested: bool = False) -> Response:
        roles, routes = store.approval_settings(user)
        with store.scope(user) as conn:
            show_contributors = app_pages.contributor_display(conn)
        return shell(request, user, "settings.html", status, section="settings",
                     show_contributors=show_contributors,
                     projects=store.projects(user), managed=store.projects(user, manage=True),
                     error=error, form=form or {}, roles=roles, routes=routes,
                     approval_error=approval_error, oauth_enabled=oauth is not None,
                     client_error=client_error, client=client, mail_enabled=bool(settings.smtp_host),
                     mail_off=MAIL_OFF, mail_zone=settings.digest_timezone, mail_error=mail_error,
                     mail_tested=mail_tested)

    @app.get("/settings")
    def settings_view(request: Request) -> Response:
        user = identity(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        if not is_admin(user):
            return Response(status_code=404)
        return settings_page(request, user)

    @app.post("/settings/projects")
    def project_create(
        request: Request,
        csrf: Annotated[str, Form(max_length=128)],
        slug: Annotated[str, Form(max_length=64)],
        name: Annotated[str, Form(max_length=120)],
        hive_name: Annotated[str, Form(max_length=120)],
        sign_in_group: Annotated[str, Form(max_length=256)],
    ) -> Response:
        user = identity(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        if not is_admin(user):
            return Response(status_code=404)
        if not csrf_matches(request, csrf):
            return Response(status_code=403)
        form = {"slug": slug.strip(), "name": name.strip(), "hive_name": hive_name.strip(),
                "sign_in_group": sign_in_group.strip()}
        if (not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", form["slug"]) or
                any(not v or not v.isprintable() for v in form.values())):
            return settings_page(request, user, status=422, form=form,
                                 error="Enter all fields and use lowercase letters, digits or hyphens for the slug.")
        try:
            store.add_project(user, **form)
        except psycopg.errors.UniqueViolation:
            return settings_page(request, user, status=409, form=form,
                                 error="A project already uses that slug.")
        return RedirectResponse("/settings", status_code=303)

    def settings_writer(request: Request, csrf: str) -> Identity | Response:
        user = identity(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        if not is_admin(user):
            return Response(status_code=404)
        return user if csrf_matches(request, csrf) else Response(status_code=403)

    @app.post("/settings/email/test")
    def test_digest(request: Request, csrf: Annotated[str, Form(max_length=128)]) -> Response:
        user = settings_writer(request, csrf)
        if isinstance(user, Response):
            return user
        try:
            digests.test(user)
        except ValueError as exc:
            return settings_page(request, user, status=422, mail_error=str(exc))
        except OSError as exc:
            LOG.warning("Hive test digest failed (%s)", type(exc).__name__)
            return settings_page(request, user, status=502, mail_error="Hive could not send the test digest.")
        return settings_page(request, user, mail_tested=True)

    @app.post("/settings/contributors")
    def contributor_settings(request: Request, csrf: Annotated[str, Form(max_length=128)],
                             enabled: Annotated[bool, Form()]) -> Response:
        user = settings_writer(request, csrf)
        if isinstance(user, Response):
            return user
        app_pages.set_contributor_display(store, user, enabled)
        return RedirectResponse("/settings#contributors", status_code=303)

    @app.post("/settings/approval/roles")
    def approver_role(request: Request, csrf: Annotated[str, Form(max_length=128)],
                      name: Annotated[str, Form(max_length=120)],
                      sign_in_group: Annotated[str, Form(max_length=256)]) -> Response:
        user = settings_writer(request, csrf)
        if isinstance(user, Response):
            return user
        name, sign_in_group = name.strip(), sign_in_group.strip()
        if (not name or not sign_in_group or not name.isprintable() or name == "Administrator"
                or not sign_in_group.isprintable()):
            return settings_page(request, user, status=422, approval_error="Enter a role name and sign-in group.")
        store.save_role(user, name, sign_in_group)
        return RedirectResponse("/settings#approval", status_code=303)

    @app.post("/settings/approval/route")
    def approval_route(request: Request, csrf: Annotated[str, Form(max_length=128)],
                       project: Annotated[str, Form(max_length=64)] = "",
                       level_1: Annotated[str, Form(max_length=120)] = "",
                       level_2: Annotated[str, Form(max_length=120)] = "",
                       level_3: Annotated[str, Form(max_length=120)] = "",
                       level_4: Annotated[str, Form(max_length=120)] = "") -> Response:
        user = settings_writer(request, csrf)
        if isinstance(user, Response):
            return user
        roles = [level_1, level_2, level_3, level_4]
        while roles and not roles[-1]:
            roles.pop()
        try:
            store.save_approval_route(user, project, roles)
        except ProjectUnavailable:
            return Response(status_code=404)
        except ValueError as error:
            return settings_page(request, user, status=422, approval_error=str(error))
        return RedirectResponse("/settings#approval", status_code=303)

    @app.post("/settings/connector-clients")
    def connector_client(request: Request, csrf: Annotated[str, Form(max_length=128)],
                         name: Annotated[str, Form(max_length=120)],
                         redirect_uri: Annotated[str, Form(max_length=1024)]) -> Response:
        user = settings_writer(request, csrf)
        if isinstance(user, Response):
            return user
        if oauth is None:
            return Response(status_code=404)
        try:
            client = oauth.register_settings_client(name.strip(), redirect_uri.strip())
        except OAuth2Error:
            return settings_page(request, user, status=422, client_error="Enter a name and an exact HTTPS or loopback redirect URI.")
        return settings_page(request, user, status=201, client=client)

    @app.get("/")
    def home() -> Response:
        return RedirectResponse("/knowledge", status_code=303)

    @app.get("/memos/{card_id}")
    def note_detail(request: Request, card_id: str) -> Response:
        user = identity(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        note = store.note(user, card_id) if re.fullmatch(r"[a-f0-9]{32}", card_id) else None
        if note is None:
            return Response(status_code=404)
        projects = store.projects(user)
        current = next((p for p in projects if p["slug"] == note["project_slug"]), None)
        with store.scope(user) as conn:
            show_contributors = app_pages.contributor_display(conn)
        return shell(request, user, "note.html", section="notes", projects=projects, current=current,
                     note=note, state=STATE_LABELS[CardState(note["status"])],
                     show_contributors=show_contributors and (note["is_reviewer"] or note["submitted_by"] == user.subject))

    def review_view(request: Request, view: str, project: str | None, *, level: int | None = None,
                    clarification: bool = False, slowest: bool = False, day: date | None = None,
                    number: int = 1, days: int = 30, person: str | None = None,
                    from_learn: bool = False, prefs: Preferences | None = None,
                    mail_error: str = "") -> Response:
        user = identity(request)
        if not user:
            if view == "notes" and project is None:
                return notes_signin(request, "/notes")
            return RedirectResponse("/login", status_code=303)
        projects = store.projects(user)
        current = next((p for p in projects if p["slug"] == project), None)
        if project is not None and current is None:
            return Response(status_code=404)
        prefix = f"/projects/{project}" if project else ""
        context: dict[str, Any] = {"projects": projects, "current": current, "prefix": prefix, "viewer": user.subject,
                   "project_names": {p["slug"]: p["name"] for p in projects}}
        if view == "notes":
            owner = digests.person(user) if project is None else None
            return shell(request, user, "notes.html", 422 if mail_error else 200, section="notes", **context,
                         level=level, clarification=clarification, from_learn=from_learn,
                         **app_pages.notes(store, user, project, level, clarification),
                         prefs=prefs or Preferences(**(owner["digest_settings"] if owner else {})),
                         mail_enabled=bool(settings.smtp_host), mail_off=MAIL_OFF, mail_zone=settings.digest_timezone,
                         mail_error=mail_error, verified_email=bool(owner and owner["verified_email"]))
        if view == "overview":
            show_alarms = project is None and is_admin(user)
            with store.scope(user) as conn:
                courses_now = learning.catalogue(conn, corpus)
                flags = learning.flag_totals(conn, courses_now.courses)
                learn_due = learning.due_count(conn, corpus, courses_now)
            return shell(request, user, "overview.html", section="overview", **context,
                         learn_due=learn_due,
                         learn={"courses": len(courses_now.courses), "held": courses_now.held,
                                "questions": sum(len(each.live()) for each in courses_now.courses.values()),
                                "paused": sum(len(each.paused) for each in courses_now.courses.values()),
                                "flags": flags},
                         digest_alarm=show_alarms and digests.alarm(),
                         backup_alarm=show_alarms and backup_late(settings.backup_dir),
                         **app_pages.overview(store, user, project))
        if view == "decisions":
            rows = app_pages.decisions(store, user, project, day=day, slowest=slowest, page=number)
            return shell(request, user, "decisions.html", section="overview", **context,
                         decisions=rows[:app_pages.HISTORY_PAGE], more=len(rows) > app_pages.HISTORY_PAGE,
                         number=number, slowest=slowest, day=day)
        data = app_pages.contributors(store, user, project, days, person)
        if data is None:
            return Response(status_code=404)
        if view == "export":
            out = StringIO(newline="")
            writer = csv.writer(out)
            writer.writerow(("Contributor", "Projects", "In the Hive", "Declined", "Waiting"))
            for row in data["people"]:
                writer.writerow((csv_text(row["name"]), csv_text("; ".join(sorted(row["projects"]))),
                                 row["approved"], row["declined"], row["waiting"]))
            return Response(out.getvalue(), media_type="text/csv",
                            headers={"Content-Disposition": 'attachment; filename="hive-contributors.csv"'})
        return shell(request, user, "contributor.html" if person else "contributors.html",
                     section="overview", **context, days=days, **data)

    @app.get("/notes")
    @app.get("/projects/{project}/notes")
    def notes_view(request: Request, project: str | None = None,
                   level: Annotated[int | None, Query(ge=1, le=4)] = None,
                   clarification: bool = False,
                   origin: Annotated[str, Query(alias="from", max_length=16)] = "") -> Response:
        return review_view(request, "notes", project, level=level, clarification=clarification,
                           from_learn=origin == "learn")

    @app.get("/overview")
    @app.get("/projects/{project}/overview")
    def overview_view(request: Request, project: str | None = None) -> Response:
        return review_view(request, "overview", project)

    @app.get("/overview/decisions")
    @app.get("/projects/{project}/overview/decisions")
    def decisions_view(request: Request, project: str | None = None, day: date | None = None,
                       slowest: bool = False, number: Annotated[int, Query(ge=1, le=10000)] = 1) -> Response:
        return review_view(request, "decisions", project, day=day, slowest=slowest, number=number)

    @app.get("/overview/contributors")
    @app.get("/projects/{project}/overview/contributors")
    def contributors_view(request: Request, project: str | None = None,
                          days: Annotated[int, Query(ge=1, le=90)] = 30) -> Response:
        return review_view(request, "contributors", project, days=days)

    @app.get("/overview/contributors.csv")
    @app.get("/projects/{project}/overview/contributors.csv")
    def contributors_export(request: Request, project: str | None = None,
                            days: Annotated[int, Query(ge=1, le=90)] = 30) -> Response:
        return review_view(request, "export", project, days=days)

    @app.get("/overview/contributors/{person}")
    @app.get("/projects/{project}/overview/contributors/{person}")
    def contributor_view(request: Request, person: str, project: str | None = None,
                         days: Annotated[int, Query(ge=1, le=90)] = 30) -> Response:
        if not re.fullmatch(r"[a-f0-9]{64}", person):
            return Response(status_code=404)
        return review_view(request, "contributors", project, days=days, person=person)

    def notes_signin(request: Request, destination: str) -> Response:
        request.session["after_signin"] = destination
        return RedirectResponse("/login", status_code=303)

    @app.get("/notes/delivery")
    def setup_view(request: Request) -> Response:
        user = identity(request)
        if not user:
            return notes_signin(request, "/notes/delivery")
        title, intro, prompt, platforms = setup
        return shell(request, user, "delivery-setup.html", section="notes", projects=store.projects(user),
                     title=title, intro=intro, prompt=prompt, platforms=platforms)

    @app.get("/email/unsubscribe/{code}")
    def unsubscribe_view(request: Request, code: str) -> Response:
        valid = digests.unsubscribe_id(code) is not None
        return page(request, "unsubscribe.html", 200 if valid else 404, valid=valid)

    @app.post("/email/unsubscribe/{code}")
    def unsubscribe_email(request: Request, code: str,
                          action: Annotated[str, Form(alias="List-Unsubscribe", max_length=32)]) -> Response:
        key = digests.unsubscribe_id(code)
        if key is None or action != "One-Click":
            return page(request, "unsubscribe.html", 404, valid=False)
        digests.unsubscribe(key)
        return page(request, "unsubscribe.html", valid=True, unsubscribed=True)

    @app.post("/notes/email")
    def save_digest(request: Request, csrf: Annotated[str, Form(max_length=128)],
                    enabled: Annotated[bool, Form()], hour: Annotated[int, Form(ge=0, le=23)],
                    zone: Annotated[str, Form(max_length=128)] = "",
                    pause_until: Annotated[str, Form(max_length=10)] = "") -> Response:
        user = identity(request)
        if not user:
            return notes_signin(request, "/notes")
        if not csrf_matches(request, csrf):
            return Response(status_code=403)
        prefs = Preferences(enabled, hour, zone.strip(), pause_until)
        try:
            if prefs.zone:
                timezone(prefs.zone)
            if prefs.pause_until and date.fromisoformat(prefs.pause_until).isoformat() != prefs.pause_until:
                raise ValueError("Expected a date in YYYY-MM-DD format.")
        except ValueError:
            return review_view(request, "notes", None, prefs=prefs,
                               mail_error="Enter an IANA time zone and a valid resume date.")
        digests.save(user, prefs)
        return RedirectResponse("/notes#daily-email", status_code=303)

    def reader(request: Request) -> tuple[Identity, dict[str, Any], tuple[str, ...]] | Response:
        """Who reads a Knowledge or Ask page, and which projects' cards and records it may show.

        The scope comes from the signed-in person's memberships and the project in the path. No
        handler below declares a `project` parameter: on the workspace routes FastAPI would read
        it from the query string.
        """
        project = request.path_params.get("project")
        user = identity(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        projects = store.projects(user)
        current = next((p for p in projects if p["slug"] == project), None)
        if project is not None and current is None:
            return Response(status_code=404)
        scope = tuple(sorted(client_folders(projects))) if project is None else (project,)
        context: dict[str, Any] = {
            "projects": projects, "current": current,
            "prefix": f"/projects/{project}" if project else "",
            "project_names": {p["slug"]: p["name"] for p in projects},
            "kind_names": browse.KIND_NAMES, "record_kind": browse.record_kind,
            "client_of": client_of_id,
        }
        return user, context, scope

    @app.get("/knowledge")
    @app.get("/projects/{project}/knowledge")
    def knowledge_view(request: Request,
                       show: Literal["cards", "records", "database"] = "cards",
                       number: Annotated[int, Query(ge=1, le=10000)] = 1,
                       after: Annotated[str, Query(max_length=512)] = "") -> Response:
        found = reader(request)
        if isinstance(found, Response):
            return found
        user, context, scope = found
        if corpus is None:
            return shell(request, user, "section.html", section="knowledge", **context,
                         info=SECTIONS["knowledge"])
        here = f"{context['prefix']}/knowledge"
        rows: list[dict] = []
        previous = following = problem = None
        if show == "database":
            page_of = browse.database_objects(corpus, after or None)
            rows = page_of["cards"]
            if page_of["next_after"]:
                following = f"{here}?{urlencode({'show': show, 'after': page_of['next_after']})}"
            if after:
                previous = f"{here}?show={show}"
        else:
            try:
                every = (browse.record_list if show == "records" else browse.cards)(corpus, scope)
            except RecordError as error:
                every, problem = [], browse.unreadable(error)
            start = (number - 1) * browse.PAGE
            rows = every[start:start + browse.PAGE]
            if number > 1:
                previous = f"{here}?show={show}&number={number - 1}"
            if start + browse.PAGE < len(every):
                following = f"{here}?show={show}&number={number + 1}"
        return shell(request, user, "knowledge.html", section="knowledge", **context, show=show,
                     rows=rows, previous=previous, next=following, problem=problem,
                     has_database=browse.has_database_objects(corpus))

    @app.get("/ask")
    @app.get("/projects/{project}/ask")
    def ask_view(request: Request,
                 q: Annotated[str, Query(max_length=500)] = "") -> Response:
        found = reader(request)
        if isinstance(found, Response):
            return found
        user, context, scope = found
        project = request.path_params.get("project")
        if corpus is None:
            return shell(request, user, "section.html", section="ask", **context,
                         info=SECTIONS["ask"])
        query = q.strip()
        groups: list[dict] = []
        database: list[dict] = []
        problem = None
        if query:
            try:
                if project is None:
                    groups = browse.grouped_search(corpus, query, scope)
                else:
                    groups = [{"client": project, **browse.search(corpus, query, project)}]
                database = browse.search_database_objects(corpus, query)
            except RecordError as error:
                problem = browse.unreadable(error)
        return shell(request, user, "ask.html", section="ask", **context, query=query,
                     groups=groups, database=database, problem=problem)

    @app.get("/knowledge/card")
    @app.get("/projects/{project}/knowledge/card")
    def card_view(request: Request,
                  card_id: Annotated[str, Query(alias="id", max_length=512)]) -> Response:
        found = reader(request)
        if isinstance(found, Response):
            return found
        user, context, scope = found
        card = browse.card(corpus, card_id, request.path_params.get("project")) if corpus else None
        if card is None:
            # A card that is not in the served corpus may have versions, which its old links must show.
            if versions_of(user, scope, card_id) is None:
                return Response(status_code=404)
            return RedirectResponse(f"{request.url.path}/history?{request.url.query}", status_code=303)
        with store.scope(user) as conn:
            has_history = history.recorded(conn, card_id)
        return shell(request, user, "card.html", section="knowledge", **context, card=card,
                     has_history=has_history)

    def versions_of(user: Identity, scope: tuple[str, ...], card_id: str) -> list[dict] | None:
        """A card's versions, for a reader whose scope may open the card."""
        if "\x00" in card_id or not may_read(scope, card_id):
            return None
        try:
            return history.versions(store, user, card_id)
        except ValueError:
            return None

    def versioned(request: Request, card_id: str) -> tuple[Identity, dict[str, Any], list[dict]] | Response:
        """What a history page needs: the reader, the versions, the card's page if it has one and
        whether search returns it."""
        found = reader(request)
        if isinstance(found, Response):
            return found
        user, context, scope = found
        versions = versions_of(user, scope, card_id)
        if versions is None:
            return Response(status_code=404)
        client = client_of_id(card_id)
        # A client card has its page in its own project, also when reached from the workspace.
        listed = browse.card(corpus, card_id, client) if corpus else None
        context["card_page"] = (f"/projects/{client}" if client else context["prefix"]) if listed else None
        context["searched"] = listed is not None and not listed["notice"]
        return user, context, versions

    @app.get("/knowledge/card/history")
    @app.get("/projects/{project}/knowledge/card/history")
    def history_view(request: Request,
                     card_id: Annotated[str, Query(alias="id", max_length=512)]) -> Response:
        found = versioned(request, card_id)
        if isinstance(found, Response):
            return found
        user, context, versions = found
        return shell(request, user, "history.html", section="knowledge", **context, card_id=card_id,
                     versions=versions)

    @app.get("/knowledge/card/compare")
    @app.get("/projects/{project}/knowledge/card/compare")
    def compare_view(request: Request,
                     card_id: Annotated[str, Query(alias="id", max_length=512)],
                     old: Annotated[int, Query(alias="from")],
                     new: Annotated[int, Query(alias="to")]) -> Response:
        found = versioned(request, card_id)
        if isinstance(found, Response):
            return found
        user, context, versions = found
        by_id = {row["version"]: row for row in versions}
        if old not in by_id or new not in by_id:
            return Response(status_code=404)
        # The two lines that name the versions are the page's heading instead.
        lines = history.compare(store, user, card_id, old, new).split("\n")[2:]
        return shell(request, user, "compare.html", section="knowledge", **context, card_id=card_id,
                     old=by_id[old], new=by_id[new], lines=lines)

    @app.get("/knowledge/record")
    @app.get("/projects/{project}/knowledge/record")
    def record_view(request: Request, record_id: Annotated[str, Query(alias="id", max_length=512)],
                    offset: Annotated[int, Query(ge=0)] = 0) -> Response:
        found = reader(request)
        if isinstance(found, Response):
            return found
        user, context, _ = found
        project = request.path_params.get("project")
        try:
            record = browse.record(corpus, record_id, project, offset) if corpus else None
        except RecordError as error:
            return shell(request, user, "problem.html", 500, section="knowledge", **context,
                         problem=browse.unreadable(error))
        if record is None:
            return Response(status_code=404)
        return shell(request, user, "record.html", section="knowledge", **context, record=record)

    @app.get("/knowledge/asset")
    @app.get("/projects/{project}/knowledge/asset")
    def asset_view(request: Request,
                   asset_id: Annotated[str, Query(alias="id", max_length=512)]) -> Response:
        found = reader(request)
        if isinstance(found, Response):
            return found
        asset = browse.asset(corpus, asset_id, request.path_params.get("project")) if corpus else None
        if asset is None:
            return Response(status_code=404)
        return Response(asset.data, media_type=asset.mime_type)

    if clients_dir:
        request_pages.register_request_pages(app, clients_dir, reader=reader, shell=shell,
                                             csrf_matches=csrf_matches)
    learn_pages.register_learn_pages(app, store, corpus, reader=reader, shell=shell,
                                     csrf_matches=csrf_matches)

    def render_section(request: Request, section: str, project: str | None) -> Response:
        if section not in SECTIONS:
            return Response(status_code=404)
        user = identity(request)
        if not user:
            return RedirectResponse("/login", status_code=303)
        projects = store.projects(user)
        current = next((p for p in projects if p["slug"] == project), None)
        if project is not None and current is None:
            return Response(status_code=404)
        return shell(request, user, "section.html", section=section, projects=projects,
                     current=current, info=SECTIONS[section])

    @app.get("/{section}")
    def workspace_section(request: Request, section: str) -> Response:
        return render_section(request, section, None)

    @app.get("/projects/{project}/{section}")
    def project_section(request: Request, project: str, section: str) -> Response:
        return render_section(request, section, project)

    return app
