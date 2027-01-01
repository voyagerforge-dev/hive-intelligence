"""The `hive store` command: snapshots of the corpus store that CORPUS_STORE_DIR names."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from hive.core.store import SETTING, StoreError, require_store
from hive.store import snapshot


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hive store",
        description=f"Build, verify, compare and restore dated snapshots of the corpus store "
                    f"that {SETTING} names.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("build", help="copy the store's data into a new dated snapshot")
    verify = commands.add_parser("verify", help="check every file of a snapshot against its hash")
    verify.add_argument("snapshot", help="name of a snapshot of the store, or path of one")
    compare = commands.add_parser("compare", help="what was added, removed and changed")
    compare.add_argument("snapshot", help="the earlier side: a snapshot name or path")
    compare.add_argument("other", nargs="?",
                         help="the later side: a snapshot; without it, the store's data")
    restore = commands.add_parser("restore", help="copy a verified snapshot into a folder")
    restore.add_argument("snapshot", help="name of a snapshot of the store, or path of one")
    restore.add_argument("folder", help="folder that receives the files; none is replaced")
    return parser


def _run(args: argparse.Namespace) -> dict[str, object]:
    store = require_store()
    if args.command == "build":
        return snapshot.build(store)
    chosen = snapshot.find(store, args.snapshot)
    if args.command == "verify":
        return snapshot.verify(chosen)
    if args.command == "compare":
        other = None if args.other is None else snapshot.find(store, args.other)
        return snapshot.compare(chosen, other, store)
    if not args.folder.strip():
        raise StoreError("the folder to restore into is empty: name it")
    return snapshot.restore(chosen, Path(args.folder).expanduser())


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        summary = _run(args)
    except (StoreError, OSError) as refusal:
        print(f"error: {refusal}", file=sys.stderr)
        return 1
    # ASCII escapes print a file name that is not valid UTF-8.
    print(json.dumps(summary, indent=2))
    return 1 if summary.get("ok") is False else 0


if __name__ == "__main__":
    raise SystemExit(main())
