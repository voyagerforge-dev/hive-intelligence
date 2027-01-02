"""Installed entry point for database setup and the web service."""

import argparse
from importlib.metadata import version
from pathlib import Path

import psycopg
import uvicorn
from pydantic import ValidationError

from . import changes, export, git_import
from .backup import backup, restore
from .config import BackupSettings, DatabaseSettings, Settings
from .corpus import open_app_corpus
from .db import Identity, ProjectUnavailable, Store, initialize
from .digest import Digests
from .web import build_http_app


def propose(store: Store, settings: Settings, args: argparse.Namespace) -> tuple[str, int]:
    """File the folder's new and changed cards as one change by a person Hive has seen sign in."""
    with store.auth_transaction() as conn:
        seen = conn.execute("SELECT display_name, verified_email, groups FROM hive_app.seen_people "
                            "WHERE subject=%s", (args.submitted_by,)).fetchone()
    if seen is None:
        raise ValueError("Hive has not seen that person sign in, so it cannot tell their projects.")
    user = Identity(args.submitted_by, tuple(seen["groups"]), seen["display_name"], seen["verified_email"])
    edits = changes.differing(store, user, args.project, args.folder)
    card_id = changes.file_change(store, user, project=args.project, title=args.title,
                                  reason=args.reason, edits=edits, corpus=open_app_corpus(settings),
                                  display_author=seen["display_name"])
    return card_id, len(edits)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="hive app", description="Hive Intelligence web interface")
    parser.add_argument("--version", action="version", version=version("vf-hive"))
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("init-db", help="initialize the schema as its owner")
    setup.add_argument("--runtime-role", required=True, help="existing unprivileged Postgres role")
    serve = commands.add_parser("serve", help="run the app behind a TLS reverse proxy")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    commands.add_parser("send-digests", help="send eligible review digests once")
    commands.add_parser("backup", help="write an encrypted snapshot of the app database")
    recovery = commands.add_parser("restore", help="restore a snapshot into an empty database")
    recovery.add_argument("source", type=Path, help="encrypted file produced by hive app backup")
    exporting = commands.add_parser("export", help="write the current version of every card and course as folders")
    exporting.add_argument("folder", type=Path, help="an empty folder, or one an earlier export made")
    importing = commands.add_parser("import-git", help="add a corpus repository's history as card and course versions")
    importing.add_argument("repository", type=Path, help="the root of the corpus checkout")
    proposing = commands.add_parser("propose-change",
                                    help="file the cards that differ in a folder as one change for review")
    proposing.add_argument("folder", type=Path, help="card files laid out as hive app export writes them")
    proposing.add_argument("--project", required=True, help="the project whose reviewers decide")
    proposing.add_argument("--title", required=True)
    proposing.add_argument("--reason", required=True, help="why the cards change")
    proposing.add_argument("--submitted-by", required=True, metavar="SUBJECT",
                           help="the sign-in subject of the person proposing the change")
    args = parser.parse_args(argv)
    try:
        if args.command == "init-db":
            initialize(DatabaseSettings().database_dsn.get_secret_value(), args.runtime_role)
        elif args.command == "send-digests":
            settings = Settings()
            store = Store(settings.database_dsn.get_secret_value(), settings.admin_group)
            sent, failed = Digests(settings, store).run()
            print(f"Hive digests: {sent} sent, {failed} failed.")
            if failed:
                raise SystemExit(1)
        elif args.command == "export":
            store = Store(DatabaseSettings().database_dsn.get_secret_value())
            written, removed = export.export(store, args.folder.resolve())
            print(f"Hive export: {written} card files written, {removed} removed in {args.folder}.")
        elif args.command == "import-git":
            store = Store(DatabaseSettings().database_dsn.get_secret_value())
            result = git_import.import_git(store, args.repository)
            print(f"Hive import: {result.versions} versions added from {result.commits} commits.")
            for path in result.skipped:
                print(f"Skipped, not a readable file: {path}")
        elif args.command == "propose-change":
            settings = Settings()
            store = Store(settings.database_dsn.get_secret_value(), settings.admin_group)
            try:
                card_id, edits = propose(store, settings, args)
            except ProjectUnavailable as error:
                parser.error(str(error))
            print(f"Filed {edits} cards for review: {settings.public_origin}/memos/{card_id}")
        elif args.command in {"backup", "restore"}:
            recovery_settings = BackupSettings()
            dsn = recovery_settings.database_dsn.get_secret_value()
            key = recovery_settings.backup_key.get_secret_value()
            if args.command == "backup":
                if recovery_settings.backup_dir is None:
                    parser.error("Set HIVE_APP_BACKUP_DIR before running hive app backup.")
                print(f"Hive backup written to {backup(recovery_settings.backup_dir, dsn, key)}")
            else:
                restore(args.source, dsn, key)
                print("Hive backup restored.")
        else:
            # Keep authorization codes and unsubscribe links out of the access log.
            uvicorn.run(build_http_app(Settings()), host=args.host, port=args.port, access_log=False)
    except psycopg.Error as exc:
        parser.error(f"Database operation failed ({type(exc).__name__}). Check DSN and privileges.")
    except (ValidationError, ValueError, OSError) as exc:
        parser.error(str(exc))
