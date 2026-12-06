"""Authenticated snapshots of the entire Hive app schema, independent of the web role."""

import logging
import os
import stat
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
from psycopg.conninfo import conninfo_to_dict
from psycopg.pq import Conninfo

PREFIX = "hive-app-"
SUFFIX = ".dump.fernet"
LATE_AFTER_SECONDS = 26 * 60 * 60
LOG = logging.getLogger(__name__)


def _postgres(command: list[str], dsn: str, *, payload: bytes | None = None) -> bytes:
    # Keep DSN credentials out of command-line arguments. A service file can carry options
    # that libpq does not accept via environment variables.
    options = conninfo_to_dict(dsn)
    env_names = {item.keyword.decode(): item.envvar.decode()
                 for item in Conninfo.get_defaults() if item.envvar}
    if options.keys() - env_names.keys() or ("service" in options and len(options) != 1):
        raise ValueError("Use libpq environment-compatible DSN options or a standalone service DSN.")
    env = os.environ | {env_names[key]: str(value) for key, value in options.items()
                       if value is not None}
    # Neither helper needs the scheduler's encryption key or the original DSN.
    env.pop("HIVE_APP_BACKUP_KEY", None)
    env.pop("HIVE_APP_DATABASE_DSN", None)
    try:
        return subprocess.run(
            command, env=env, input=payload if payload is not None else b"",
            capture_output=True, check=True,
        ).stdout
    except FileNotFoundError as exc:
        raise ValueError(f"Install PostgreSQL client tools: {command[0]} was not found.") from exc
    except subprocess.CalledProcessError as exc:
        # Diagnostics may quote stored data or credentials. Do not send them to scheduler logs.
        raise ValueError(
            f"{command[0]} failed (exit {exc.returncode}). Check the DSN, PostgreSQL client "
            "version and database privileges; for restore, use an empty database."
        ) from exc


def backup(directory: Path, dsn: str, key: str) -> Path:
    if not directory.is_dir():
        raise ValueError("HIVE_APP_BACKUP_DIR must exist and be a directory.")
    cipher = Fernet(key)
    dump = _postgres(["pg_dump", "--format=custom", "--schema=hive_app", "--strict-names",
                      "--no-password"], dsn)
    destination = directory / f"{PREFIX}{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{uuid4().hex}{SUFFIX}"
    # Rename only after writing and syncing the ciphertext. A partial write is not a copy.
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, prefix=".hive-backup-", delete=False) as file:
            temporary = Path(file.name)
            file.write(cipher.encrypt(dump))
            file.flush()
            os.fsync(file.fileno())
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return destination


def restore(source: Path, dsn: str, key: str) -> None:
    try:
        dump = Fernet(key).decrypt(source.read_bytes())
    except InvalidToken as exc:
        raise ValueError("The backup cannot be authenticated. Check the file and HIVE_APP_BACKUP_KEY.") from exc
    # No --clean or --create. An existing hive_app schema conflicts; any failure rolls back.
    # Keep ACLs so this also restores the grants to the existing unprivileged app role.
    _postgres(["pg_restore", "--dbname=", "--single-transaction", "--no-owner", "--no-password"],
              dsn, payload=dump)


def backup_late(directory: Path | None) -> bool:
    if directory is None:
        return False
    cutoff = time.time() - LATE_AFTER_SECONDS
    try:
        for path in directory.iterdir():
            if not (path.name.startswith(PREFIX) and path.name.endswith(SUFFIX)):
                continue
            try:
                info = path.stat(follow_symlinks=False)
            except FileNotFoundError:  # Retention may remove a copy during the scan.
                continue
            if stat.S_ISREG(info.st_mode) and info.st_size > 0 and info.st_mtime > cutoff:
                return False
    except OSError as exc:
        LOG.warning("Backup directory check failed (%s)", type(exc).__name__)
    return True
