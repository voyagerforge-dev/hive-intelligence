"""The corpus store: an optional folder outside Git for the files that Hive generates.

An operator names it with CORPUS_STORE_DIR. The generators then write below its data folder,
which is laid out like a corpus folder, and `hive store` keeps dated snapshots of that folder
beside it. Unset, generated files go where the caller says, as for a corpus kept in Git.
"""
from __future__ import annotations

import os
from pathlib import Path

from hive.core.corpus import require_dir, within

SETTING = "CORPUS_STORE_DIR"
DATA = "data"
SNAPSHOTS = "snapshots"
# The folder name that `hive ingest build-reference` looks for in a corpus folder.
INGEST_RUNS = "ingest-runs"


class StoreError(ValueError):
    """The store setting is wrong, or a path does not fit the store."""


def require_store() -> Path:
    """The configured store, resolved, or a refusal that names the setting."""
    try:
        store = require_dir(os.environ.get(SETTING, ""), setting=SETTING,
                            what="the corpus store").resolve()
    except SystemExit as refusal:
        # Also raised inside the ingest MCP server, which must not exit on a tool call.
        raise StoreError(str(refusal)) from None
    # The folders below are checked too, because each may be a link into a work tree.
    for folder in (store, (store / DATA).resolve(), (store / SNAPSHOTS).resolve()):
        tree = next((p for p in (folder, *folder.parents) if (p / ".git").exists()), None)
        if tree is not None:
            raise StoreError(
                f"{SETTING}={store} is inside the Git work tree {tree}. The store holds "
                "generated data, which stays out of Git: name a folder outside it.")
    return store


def output_folder(given: str | None, *default: str, option: str) -> str | None:
    """Where a generator writes.

    Without a store, `given` as it is. With one, the answer is the full path of `given`, or of
    `default` below the data folder when `given` is None. It must lie below that folder.
    """
    if SETTING not in os.environ:
        return given
    data = require_store() / DATA
    # A `~` that the shell left alone is expanded here, so the checked path is the written one.
    target = data.joinpath(*default) if given is None else Path(given).expanduser()
    if (given is not None and not given.strip()) or not within(target, data.resolve()):
        named = str(target) if given is None else f"{option} {given!r}"
        raise StoreError(
            f"{named} is outside the corpus store. With {SETTING} set, generated files stay "
            f"below {data}: leave {option} out, or name a folder there.")
    # Client records land here, so only their owner reads them.
    data.mkdir(mode=0o700, exist_ok=True)
    return str(target.resolve())
