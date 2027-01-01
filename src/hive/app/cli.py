"""Installed entry point for database setup and the web service."""

import argparse
from importlib.metadata import version
from pathlib import Path

import psycopg
import uvicorn
from pydantic import ValidationError

from .backup import backup, restore
from .config import BackupSettings, DatabaseSettings, Settings
from .db import Store, initialize
from .digest import Digests
from .web import build_http_app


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
