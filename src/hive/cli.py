"""The `hive` command, the one entry point for every job.

Each job is imported only when it is asked for, so `hive` starts with the base install and a job
whose extra is missing says which one to add.
"""
from __future__ import annotations

import importlib
import sys
from importlib.metadata import version
from typing import NamedTuple


class Job(NamedTuple):
    module: str
    """The module whose `main(argv)` runs it."""
    extra: str | None
    """The extra that installs what it needs; None when the base install is enough."""
    help: str
    first: tuple[str, ...] = ()
    """Arguments its parser is given before the caller's."""


JOBS = {
    "serve": Job("hive.serve.server", "serve", "serve cards and records over MCP and REST",
                 ("serve",)),
    "eval-deep": Job("hive.serve.server", "serve", "evaluate live retrieval over many turns",
                     ("eval-deep",)),
    "app": Job("hive.app.cli", "app", "the web app: init-db, serve, send-digests, backup, restore, "
                                      "export, import-git, propose-change"),
    "ingest": Job("hive.ingest.cli", "ingest", "turn a folder of documents into corpus records"),
    "apispec": Job("hive.apispec.cli", None, "catalogue API specifications"),
    "store": Job("hive.store.cli", None, "snapshot, verify and restore the corpus store"),
    "dbparse": Job("hive.dbparse.run", "dbparse", "turn database schemas into cards"),
    "recipes": Job("hive.recipes.cli", "app", "check a folder of API request recipes"),
}

# Grouped commands, `hive <group> <name>`. Every module of hive.gen.scripts is in one of them.
GROUPS = {
    "corpus": ("check a corpus repository and install what it pins", {
        name: f"hive.corpus.{name.replace('-', '_')}"
        for name in ("check", "eval-refs", "schema", "pin", "install", "skills")
    }),
    "index": ("build the indexes of a corpus", {
        "build": "hive.gen.scripts.index_build",
        "generate": "hive.gen.scripts.index_generate",
    }),
    "learn": ("check and stamp training courses made from cards", {
        "check": "hive.learn.check",
        "stamp": "hive.learn.stamp",
    }),
    "cards": ("check, stamp, draft and export cards", {
        name: f"hive.gen.scripts.{name.replace('-', '_')}"
        for name in ("citation-lint", "conformance-pass", "correction-from-issue",
                     "corrections-lint", "export-notes", "facet-pass", "memory-conflict-score",
                     "memory-from-issue", "memory-lint", "pr-conflict-gate")
    }),
}


def _usage() -> str:
    rows = [(name, job.help) for name, job in JOBS.items()]
    rows += [(name, text) for name, (text, _) in GROUPS.items()]
    return "\n".join([
        "usage: hive <command> [arguments]", "",
        *(f"  {name:<12}{text}" for name, text in rows), "",
        "Run `hive <command> --help` for its arguments and `hive --version` for the version.",
    ])


def _group_usage(group: str) -> str:
    text, names = GROUPS[group]
    return "\n".join([f"usage: hive {group} <{'|'.join(names)}> [arguments]", "", text])


def main(argv: list[str] | None = None) -> int | None:
    args = sys.argv[1:] if argv is None else list(argv)
    if not args:
        print(_usage(), file=sys.stderr)
        return 2
    command, rest = args[0], args[1:]
    if command in ("-h", "--help"):
        print(_usage())
        return 0
    if command == "--version":
        print(f"hive {version('vf-hive')}")
        return 0
    if command in GROUPS:
        names = GROUPS[command][1]
        if rest[:1] in ([], ["-h"], ["--help"]):
            print(_group_usage(command), file=sys.stdout if rest else sys.stderr)
            return 0 if rest else 2
        if rest[0] not in names:
            print(f"{_group_usage(command)}\n\nhive {command}: no command {rest[0]!r}",
                  file=sys.stderr)
            return 2
        return importlib.import_module(names[rest[0]]).main(rest[1:])
    if command not in JOBS:
        print(f"{_usage()}\n\nhive: no command {command!r}", file=sys.stderr)
        return 2
    job = JOBS[command]
    try:
        module = importlib.import_module(job.module)
    except ModuleNotFoundError as error:
        if job.extra is None or (error.name or "").partition(".")[0] == "hive":
            raise
        raise SystemExit(f"hive {command} needs the {job.extra} extra: "
                         f"pip install 'vf-hive[{job.extra}]'") from None
    return module.main([*job.first, *rest])


if __name__ == "__main__":
    sys.exit(main())
