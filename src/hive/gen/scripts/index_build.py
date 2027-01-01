"""Write the search index of a corpus: one SQLite file that `hive serve` reads with INDEX_PATH.
Usage: hive index build [--concepts DIR] [--clients DIR] [--records DIR] [--out FILE]
       hive index build --cards DIR --snapshot SNAPSHOT --corpus DIR [--out FILE]
"""
import argparse
import json
from collections import Counter
from pathlib import Path

from hive.core.corpus import require_dir
from hive.core.store import SETTING, StoreError, require_store
from hive.serve import index_build
from hive.serve.config import get_settings
from hive.store import compose, snapshot


def _from_snapshot(target: Path, cards: str, taken: str, corpus: str) -> Counter[str]:
    """Put the cards and the snapshot together in `corpus`, and index what stands there."""
    folder = require_dir(cards, setting="--cards", what="the reviewed cards")
    if not corpus.strip():
        raise SystemExit("--corpus is empty: name a new folder")
    out = Path(corpus).expanduser()
    if target.resolve().is_relative_to(out.resolve()):
        raise SystemExit(f"--out {target} must be outside --corpus {out}")
    try:
        # A snapshot named by its path needs no store, so an index can be built where there is none.
        store = None if snapshot.is_path(taken) else require_store()
        with compose.composed(folder, snapshot.find(store, taken), out) as merged:
            counts = index_build.build(target, str(merged.concepts), str(merged.clients or ""),
                                       str(merged.records or ""))
    except (StoreError, OSError) as refusal:
        raise SystemExit(f"error: {refusal}") from None
    print("wrote corpus: " + json.dumps(
        {"corpus": str(out), "snapshot": merged.snapshot, "digest": merged.digest}))
    return counts


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="hive index build",
        description="Write one read-only SQLite file over the cards, database objects and "
                    "records of a corpus. --concepts, --clients, --records and --out default to "
                    "the settings of hive serve. The file holds client text when there are "
                    "clients, so protect it as CLIENTS_DIR. With --cards, --snapshot and "
                    "--corpus, it first puts reviewed cards and a snapshot of the corpus store "
                    "together in a new folder, and indexes that.")
    ap.add_argument("--concepts", metavar="DIR", help="the concept cards (CONCEPTS_DIR)")
    ap.add_argument("--clients", metavar="DIR", help="the client folders (CLIENTS_DIR)")
    ap.add_argument("--records", metavar="DIR", help="the shared records (RECORDS_DIR)")
    ap.add_argument("--out", metavar="FILE", help="the index file to write (INDEX_PATH)")
    ap.add_argument("--cards", metavar="DIR",
                    help="a corpus folder of reviewed cards, to put together with --snapshot")
    ap.add_argument("--snapshot",
                    help=f"a store snapshot: its name in the store ({SETTING}), or its path")
    ap.add_argument("--corpus", metavar="DIR",
                    help="a new folder that receives the cards and the snapshot, for hive serve")
    args = ap.parse_args(argv)
    merge = (args.cards, args.snapshot, args.corpus)
    merging = any(value is not None for value in merge)
    if merging and any(value is None for value in merge):
        ap.error("--cards, --snapshot and --corpus go together")
    if merging and any(value is not None for value in
                       (args.concepts, args.clients, args.records)):
        ap.error("--concepts, --clients and --records do not go with --snapshot, which takes "
                 "its folders from --corpus")
    settings = get_settings()

    def given(option: str | None, setting: str) -> str:
        # An option that is given and empty stays empty: it turns the setting off.
        return setting if option is None else option

    out = given(args.out, settings.index_path).strip()
    if not out:
        raise SystemExit("no output file: pass --out or set INDEX_PATH")
    target = Path(out).expanduser()
    if merging:
        counts = _from_snapshot(target, *merge)
    else:
        counts = index_build.build(target, given(args.concepts, settings.concepts_dir),
                                   given(args.clients, settings.clients_dir),
                                   given(args.records, settings.records_dir))
    print(index_build.summary(target, counts))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
