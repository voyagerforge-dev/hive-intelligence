"""`hive corpus eval-refs`: every card an evaluation question expects is in the corpus."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path, PurePosixPath

from hive.core.corpus import CLIENTS, CONCEPTS
from hive.corpus.manifest import ROOT_HELP, Corpus, corpus_root, open_corpus
from hive.corpus.policy import load_policy

# Record keys that name one card, beside the expected_card_ids list.
SCALAR_KEYS = ("expects_correction",)


def _resolves(card_id: object, corpus: Corpus, client_queries: bool) -> bool:
    if not isinstance(card_id, str) or not card_id or "\\" in card_id:
        return False
    base: Path | None = corpus.concepts
    relative = PurePosixPath(card_id.removeprefix(f"{CONCEPTS}/"))
    if client_queries and card_id.startswith(f"{CLIENTS}/"):
        base = corpus.clients
        relative = PurePosixPath(card_id.removeprefix(f"{CLIENTS}/"))
    if base is None or relative.is_absolute() or ".." in relative.parts:
        return False
    candidate = (base / f"{relative}.md").resolve()
    return candidate.is_relative_to(base.resolve()) and candidate.is_file()


def _is_client(name: object, corpus: Corpus) -> bool:
    return (isinstance(name, str) and PurePosixPath(name).parts == (name,) and name != ".."
            and corpus.clients is not None and (corpus.clients / name).is_dir())


def check(corpus: Corpus, client_queries: bool, files: list[Path]) -> tuple[int, list[str]]:
    checked = 0
    errors = []
    for path in files:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            where = f"{path.relative_to(corpus.root).as_posix()}:{number}"
            try:
                record = json.loads(line)
                if not isinstance(record, dict):
                    raise TypeError("query must be an object")
                if not client_queries and "client" in record:
                    errors.append(f"{where}: client-scoped queries are not allowed")
                elif record.get("client") is not None and not _is_client(record["client"], corpus):
                    errors.append(f"{where}: client {record['client']!r} has no clients/ directory")
                ids = record.get("expected_card_ids")
                if not isinstance(ids, list) or not ids:
                    raise ValueError("expected_card_ids must be a non-empty list")
                for card_id in ids + [record[key] for key in SCALAR_KEYS if record.get(key)]:
                    checked += 1
                    if not _resolves(card_id, corpus, client_queries):
                        errors.append(f"{where}: unresolved card {card_id!r}")
            except (ValueError, TypeError) as error:
                errors.append(f"{where}: {error}")
    return checked, errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hive corpus eval-refs",
        description="Resolve every card that the evaluation sets (*.jsonl) of a corpus expect.")
    parser.add_argument("--root", help=ROOT_HELP)
    args = parser.parse_args(argv)
    corpus = open_corpus(corpus_root(args.root))
    rules = load_policy(corpus.root).eval
    files = sorted(corpus.eval.glob("*.jsonl")) if corpus.eval else []
    if not files:
        if rules.allow_empty:
            print("0 evaluation sets (allowed by eval.allow_empty)")
            return 0
        print("FAIL: no evaluation sets in the manifest's eval folder", file=sys.stderr)
        return 1
    checked, errors = check(corpus, rules.client_queries, files)
    print(f"{len(files)} evaluation sets, {checked} card references checked")
    for error in errors:
        print(f"FAIL: {error}", file=sys.stderr)
    if not errors:
        print("all references resolve")
    return int(bool(errors))
