"""The corpus folder: where it is, how it is laid out, and what every job agrees on.

The jobs that write a corpus and the jobs that read it share these rules, or a card one job files
is invisible to another.

The corpus became a separate repository on 2026-08-11. Nothing about where it sits on
disk follows from where this code is installed, so every tool that reads it is *told*,
through its own ``config.py``, and refuses when it has not been.

This module exists because the alternative was tried and failed silently. Code that used
to reach sideways inside one tree kept walking up the directory chain after the split and
landed in the *engine* repository, which has no ``concepts/`` and no approved taxonomies.
Nothing raised: :func:`pathlib.Path.rglob` over a directory that is not there yields
nothing and reports nothing, so the tools carried on over an empty corpus and produced
confident, wrong output. Directory arithmetic from ``__file__`` is fine for finding a
package's own files and is never right for finding another repository's.

The check is deliberately "set, and a directory", not "looks like a corpus". A corpus that
has not been generated yet legitimately contains almost nothing, and a heuristic that
rejects it would replace one wrong answer with another.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path

import yaml

CONCEPTS = "concepts"
CLIENTS = "clients"
MEMORY = "memory"
ISSUES = "issues"
# {the type of a client card: its folder under clients/<client>/}
CLIENT_FOLDERS = {"memory": MEMORY, "issue": ISSUES}
CLIENT_SCOPED_TYPES = tuple(CLIENT_FOLDERS)

# A table with more rows than this is bulk: ingest keeps it apart and the server answers for it
# with a summary only.
BULK_TABLE_ROWS = 10_000

_WHY_NO_DEFAULT = (
    "The corpus is kept apart from the engine, in the operator's own storage, and nothing "
    "about where it sits on disk follows from where this code is installed. There is no "
    "default worth guessing: "
    "a guess resolves to a directory that exists, is not yours, and holds nothing, which "
    "reads exactly like a corpus with nothing in it."
)


def require_dir(value: str, *, setting: str, what: str) -> Path:
    """Return ``value`` as an existing directory, or exit naming the setting that is wrong.

    Refusing up front is the whole point: it is the difference between a run that says why
    it stopped and a run that reports success over zero cards.
    """
    if not str(value).strip():
        raise SystemExit(
            f"{setting} is not set, so there is no way to find {what}.\n{_WHY_NO_DEFAULT}")
    path = Path(value).expanduser()
    if not path.is_dir():
        raise SystemExit(
            f"{setting}={value} is not a directory (resolved to {path.resolve()}), "
            f"so {what} cannot be read.\n{_WHY_NO_DEFAULT}")
    return path


_FRONTMATTER = re.compile(
    r"\A\ufeff?---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.MULTILINE | re.DOTALL)


# What a card that cannot be read raises from `read_text` and `split_card`: bytes that are no text,
# broken YAML, and a value YAML itself refuses, such as 30 February. A job that reads many cards
# catches these for each card, so that one of them does not stop the others.
UNREADABLE = (yaml.YAMLError, ValueError, OverflowError, RecursionError)


def unreadable_reason(error: Exception) -> str:
    """Why a card cannot be read, in one line. A line number counts from the top of the card."""
    if isinstance(error, yaml.MarkedYAMLError) and error.problem_mark is not None:
        # The YAML starts on the second line of the card and the mark counts from zero.
        return f"{error.problem} (line {error.problem_mark.line + 2})"
    return " ".join(str(error).split())[:200]


def split_card(text: str, loader: type[yaml.SafeLoader] = yaml.SafeLoader) -> tuple[dict, str]:
    """(frontmatter, body) of a card; no frontmatter gives ({}, text)."""
    # Only a leading mapping is metadata; scalar paragraphs between thematic breaks are prose.
    match = _FRONTMATTER.match(text)
    if match is not None:
        fm = yaml.load(match[1], Loader=loader)
        if isinstance(fm, dict):
            return fm, text[match.end():]
    return {}, text


def client_card_type(parts: Sequence[str]) -> str | None:
    """The type of the card at these path parts below clients/, or None when it is no card."""
    if len(parts) < 3:
        return None
    return next((kind for kind, folder in CLIENT_FOLDERS.items() if parts[1] == folder), None)


def within(path: Path, root: Path) -> bool:
    """Whether `path`, with its links followed, is inside the already resolved `root`.

    A corpus walk asks this so that a link cannot pull in a file from outside the corpus.
    """
    return path.resolve().is_relative_to(root)
