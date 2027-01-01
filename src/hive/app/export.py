"""Every current card as plain Markdown folders, which the search server and index read."""

import json
import os
from pathlib import Path

import yaml
from psycopg import Connection
from psycopg.rows import DictRow

from hive.core.corpus import CLIENTS, CONCEPTS, split_card, within
from hive.serve.lifecycle import ENDED_STATUSES
from hive.serve.resolver import client_of_id

from . import history
from .db import Identity, Store
from .review_checks import corpus_path

# Names the files the export owns. It never changes or removes any other file.
MANIFEST = "hive-export.json"
LOCK = 626154230


def check_folder(folder: Path) -> Path:
    """The folder an export may write: a missing one, an empty one or an earlier export."""
    folder = Path(folder)
    if not folder.is_absolute():
        raise ValueError("Name the export folder as an absolute path.")
    if folder.exists() and (not folder.is_dir()
                            or any(folder.iterdir()) and not (folder / MANIFEST).is_file()):
        raise ValueError(f"{folder} holds files that are not a Hive export. Name an empty folder.")
    return folder


def prepare(folder: Path) -> Path:
    """Make a new export folder readable as an empty corpus, so that the app can serve it."""
    folder = check_folder(folder)
    folder.mkdir(parents=True, exist_ok=True)
    if not (folder / MANIFEST).is_file():
        _own(folder, set())
    for name in (CONCEPTS, CLIENTS):
        (folder / name).mkdir(exist_ok=True)
    return folder


def _replace(path: Path, data: bytes) -> None:
    # Not a tempfile: those are readable by this user only, and the search server may be another.
    partial = path.with_name(f".{path.name}.partial")
    partial.write_bytes(data)
    os.replace(partial, path)


def _owned(folder: Path) -> set[str]:
    manifest = folder / MANIFEST
    if not manifest.is_file():
        return set()
    return set(json.loads(manifest.read_text(encoding="utf-8"))["files"])


def _own(folder: Path, paths: set[str]) -> None:
    text = json.dumps({"files": sorted(paths)}, indent=1, ensure_ascii=False) + "\n"
    _replace(folder / MANIFEST, text.encode())


def _inside(folder: Path, name: str) -> Path:
    path = folder / name
    parts = Path(name).parts
    if (not parts or parts[0] not in (CONCEPTS, CLIENTS) or ".." in parts or path.is_symlink()
            or not within(path.parent, folder.resolve())):
        raise ValueError(f"The export would leave its folder at {name}.")
    return path


def write(folder: Path, cards: dict[str, str]) -> tuple[int, int]:
    """Make `folder` hold exactly these card files; return how many changed and were removed."""
    folder = check_folder(folder)
    wanted = {corpus_path(card_id): content.encode() for card_id, content in cards.items()}
    folder.mkdir(parents=True, exist_ok=True)
    owned = _owned(folder)
    # Claim the new names first, so that a run that stops halfway can be finished by the next.
    _own(folder, owned | wanted.keys())
    for name in (CONCEPTS, CLIENTS):
        (folder / name).mkdir(exist_ok=True)
    written = removed = 0
    for name, data in sorted(wanted.items()):
        path = _inside(folder, name)
        if path.is_file() and path.read_bytes() == data:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        _replace(path, data)
        written += 1
    for name in sorted(owned - wanted.keys()):
        path = _inside(folder, name)
        if path.is_file():
            path.unlink()
            removed += 1
        parent = path.parent
        while parent.parent != folder and parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent
    _own(folder, set(wanted))
    return written, removed


def _current(card_id: str, content: str) -> bool:
    """Whether the export holds this version. A search server from before shared concepts were
    filtered by status returns every concept in the folder it reads, so a retired or replaced one
    must not be there. Every server filters project notes and corrections, which therefore stay."""
    try:
        header = split_card(content)[0]
    except yaml.YAMLError:
        return True  # an imported file with an unreadable header is exported as Git had it
    # As the server reads it: a shared card that names no type is a concept.
    return (client_of_id(card_id) is not None or header.get("type", "concept") != "concept"
            or header.get("status") not in ENDED_STATUSES)


def export(store: Store, folder: Path) -> tuple[int, int]:
    """Write every current card of every project: run by the operator or the publication worker."""
    with store.scope(Identity("", ())) as conn:
        _all_cards(conn)
        return write(folder, {card_id: row["content"] for card_id, row in history.latest(conn).items()
                              if row["content"] is not None and _current(card_id, row["content"])})


def _all_cards(conn: Connection[DictRow]) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
    conn.execute("SELECT set_config('hive_app.review_worker', 'yes', true)")
