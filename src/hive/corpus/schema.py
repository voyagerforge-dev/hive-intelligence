"""`hive corpus schema`: whether this Hive supports a corpus, before a script serves it."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from hive.corpus.manifest import (
    ROOT_HELP,
    corpus_root,
    open_corpus,
    parse_manifest,
    read_file,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hive corpus schema",
        description="Exit 0 when this Hive supports the schema of a corpus manifest.")
    where = parser.add_mutually_exclusive_group()
    where.add_argument("--root", help=f"{ROOT_HELP}; its mapped folders must exist too")
    where.add_argument("--manifest", metavar="FILE",
                       help="a manifest alone, such as `git show <rev>:corpus-manifest.yaml`; "
                            "- reads standard input")
    args = parser.parse_args(argv)
    if args.manifest is not None and not args.manifest.strip():
        parser.error("--manifest is empty")
    if args.manifest is None:
        manifest = open_corpus(corpus_root(args.root)).manifest
    elif args.manifest == "-":
        manifest = parse_manifest(sys.stdin.read(), "standard input")
    else:
        manifest = parse_manifest(read_file(Path(args.manifest), "--manifest"), args.manifest)
    print(f"corpus schema {manifest.number} is supported")
    return 0
