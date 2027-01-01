"""The corrections and memory checks, run on the card history before a change is published."""

import tempfile
from collections.abc import Collection, Hashable, Mapping
from pathlib import Path
from typing import Any

import yaml
from psycopg import Connection
from psycopg.rows import DictRow

from hive.core.corpus import client_card_type, split_card
from hive.gen.scripts import corrections_lint, memory_lint
from hive.serve.resolver import card_path, client_of_id
from hive.serve.retrieval import Corpus

from . import history
from .review_checks import corpus_path


def in_corpus(corpus: Corpus | None, card_id: str) -> bool:
    return corpus is not None and card_path(corpus.concepts_dir, card_id, corpus.clients_dir) is not None


class Served:
    """The cards Hive has never recorded that a link may point at, each with its type and client.

    A link may name a shared card, or a card of `project` when one is given. An export holds
    every card (`complete`), so there a card without a version does not exist. Without an export
    or a served corpus nothing can tell, so any id passes as the card its folder says it is.
    """

    def __init__(self, corpus: Corpus | None, recorded: Collection[str] = (), project: str | None = None,
                 complete: bool = False):
        self.corpus = corpus
        # A recorded card stands or is gone by its history, whatever the served folder still holds.
        self.recorded = recorded
        self.project = project
        self.complete = complete

    def get(self, card_id: str) -> dict[str, Any] | None:
        if card_id in self.recorded or "\x00" in card_id:
            return None
        client = client_of_id(card_id)
        parts = card_id.split("/")
        kind = client_card_type(parts[1:]) if client else None
        if client not in (None, self.project) or (client and kind is None):
            return None
        if self.corpus is None:
            if self.complete:
                return None
            return {"type": kind or ("correction" if "corrections" in parts[:-1] else "concept"),
                    "client": client}
        path = card_path(self.corpus.concepts_dir, card_id, self.corpus.clients_dir)
        if path is None:
            return None
        if kind is None:
            try:
                kind = split_card(path.read_text(encoding="utf-8"))[0].get("type", "concept")
            except (yaml.YAMLError, UnicodeDecodeError):
                kind = "concept"
        return {"type": kind, "client": client}


def _listed(value: object, item: type) -> bool:
    """Whether the lints can read `value` as a list: nothing, one text, or a list of `item`."""
    return (value is None or isinstance(value, str)
            or isinstance(value, list) and all(isinstance(entry, item) for entry in value))


def _usable(card_id: str, header: object) -> bool:
    """Whether the lints can read this header: one value they cannot use stops their whole run."""
    if header is None:
        return True
    if not isinstance(header, dict) or not all(_listed(header.get(field), str)
                                               for field in ("related", "supersedes")):
        return False
    # Only the memory lint reads these: it puts tags in sets, and looks up client and product.
    return client_of_id(card_id) is None or (
        _listed(header.get("tags"), Hashable)
        and all(isinstance(header.get(field), Hashable) for field in ("client", "product")))


def _write(root: Path, cards: Mapping[str, str | None]) -> set[str]:
    """Write each card the checks can read; return the ids of those they cannot."""
    unreadable = set()
    for card_id, content in cards.items():
        if content is None:
            continue
        try:
            # Both lints read a header this way.
            parts = content.split("---", 2)
            header = yaml.safe_load(parts[1]) if len(parts) >= 3 else {}
            if not _usable(card_id, header):
                raise ValueError
        except (yaml.YAMLError, ValueError):
            unreadable.add(card_id)
            continue
        path = root / corpus_path(card_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return unreadable


def _run(root: Path, shared: Served, own: Served, unreadable: set[str]) -> tuple[set[str], set[str]]:
    # A correction is of a shared card, so to that check a project's card is never there.
    errors, warnings = corrections_lint.lint(
        root / "concepts", shared, {card_id for card_id in unreadable if client_of_id(card_id) is None})
    memory_errors, candidates = memory_lint.lint(root / "clients", root / "concepts", own, unreadable)
    conflicts = {f"possible conflict: {first} and {second}" for first, second in candidates}
    # Lint messages name files, so the temporary folder must not reach a reviewer.
    return ({item.replace(f"{root}/", "") for item in [*errors, *memory_errors]},
            {item.replace(f"{root}/", "") for item in warnings} | conflicts)


def snapshot(conn: Connection[DictRow], project: str) -> dict[str, str | None]:
    """The current cards that checking a card of `project` reads: the shared ones and its own.

    Read it under the queue lock and run `findings` after: the lints are too slow to hold it.
    """
    return {card_id: row["content"] for card_id, row in history.latest(conn).items()
            if client_of_id(card_id) in (None, project)}


def findings(current: Mapping[str, str | None], edits: Mapping[str, str | None], corpus: Corpus | None,
             project: str, complete: bool = False) -> dict:
    """What publishing `edits` would add to the checks' errors and warnings.

    A problem the cards already have is left out: it must not hold back an unrelated change.
    `complete` says that `current` holds every card there is, which is so with an export.
    """
    shared = Served(corpus, current.keys(), complete=complete)
    own = Served(corpus, current.keys(), project, complete)
    with tempfile.TemporaryDirectory(prefix="hive-checks-") as work:
        root = Path(work)
        for folder in ("concepts", "clients"):
            (root / folder).mkdir()
        before = _write(root, current)
        errors, warnings = _run(root, shared, own, before)
        # `_write` skips a header it cannot read, which would leave the card's earlier file in place.
        for card_id in edits:
            (root / corpus_path(card_id)).unlink(missing_ok=True)
        unreadable = _write(root, edits)
        after_errors, after_warnings = _run(root, shared, own, before - edits.keys() | unreadable)
    after_errors |= {f"{card_id}: the checks cannot read its header" for card_id in unreadable}
    return {"errors": sorted(after_errors - errors), "warnings": sorted(after_warnings - warnings)}
