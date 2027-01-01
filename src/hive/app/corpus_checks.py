"""The corrections and memory checks, run on the card history before a change is published."""

import tempfile
from collections.abc import Collection, Mapping
from pathlib import Path

import yaml
from psycopg import Connection
from psycopg.rows import DictRow

from hive.gen.scripts import corrections_lint, memory_lint
from hive.serve.resolver import card_path
from hive.serve.retrieval import Corpus

from . import history
from .review_checks import corpus_path


def in_corpus(corpus: Corpus | None, card_id: str) -> bool:
    return corpus is not None and card_path(corpus.concepts_dir, card_id, corpus.clients_dir) is not None


class Served:
    """The cards a link may point at that Hive has never recorded.

    With a served corpus, those it holds. Without one nothing can tell, so any id passes.
    """

    def __init__(self, corpus: Corpus | None, recorded: Collection[str] = ()):
        self.corpus = corpus
        # A recorded card stands or is gone by its history, whatever the served folder still holds.
        self.recorded = recorded

    def __contains__(self, card_id: object) -> bool:
        if not isinstance(card_id, str) or card_id in self.recorded:
            return False
        return self.corpus is None or in_corpus(self.corpus, card_id)


def _write(root: Path, cards: Mapping[str, str | None]) -> list[str]:
    """Write each card the checks can read; return the ids of those they cannot."""
    unreadable = []
    for card_id, content in cards.items():
        if content is None:
            continue
        try:
            # Both lints read a header this way, and stop the whole run on one they cannot parse.
            parts = content.split("---", 2)
            header = yaml.safe_load(parts[1]) if len(parts) >= 3 else {}
            if header is not None and not isinstance(header, dict):
                raise ValueError
        except (yaml.YAMLError, ValueError):
            unreadable.append(card_id)
            continue
        path = root / corpus_path(card_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return unreadable


def _run(root: Path, served: Served) -> tuple[set[str], set[str]]:
    errors, warnings = corrections_lint.lint(root / "concepts", served)
    memory_errors, candidates = memory_lint.lint(root / "clients", root / "concepts", served)
    conflicts = {f"possible conflict: {first} and {second}" for first, second in candidates}
    # Lint messages name files, so the temporary folder must not reach a reviewer.
    return ({item.replace(f"{root}/", "") for item in [*errors, *memory_errors]},
            {item.replace(f"{root}/", "") for item in warnings} | conflicts)


def findings(conn: Connection[DictRow], edits: Mapping[str, str | None], corpus: Corpus | None) -> dict:
    """What publishing `edits` would add to the checks' errors and warnings.

    A problem the cards already have is left out: it must not hold back an unrelated change.
    """
    current = {card_id: row["content"] for card_id, row in history.latest(conn).items()}
    served = Served(corpus, current.keys())
    with tempfile.TemporaryDirectory(prefix="hive-checks-") as work:
        root = Path(work)
        for folder in ("concepts", "clients"):
            (root / folder).mkdir()
        _write(root, current)
        errors, warnings = _run(root, served)
        for card_id, content in edits.items():
            if content is None:
                (root / corpus_path(card_id)).unlink(missing_ok=True)
        unreadable = _write(root, edits)
        after_errors, after_warnings = _run(root, served)
    after_errors |= {f"{card_id}: the header is not valid YAML" for card_id in unreadable}
    return {"errors": sorted(after_errors - errors), "warnings": sorted(after_warnings - warnings)}
