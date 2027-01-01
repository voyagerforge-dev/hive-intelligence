"""Write the search index of a corpus: one SQLite file that `hive serve` reads with INDEX_PATH.
Usage: hive index build [--concepts DIR] [--clients DIR] [--records DIR] [--out FILE]
"""
import argparse
from pathlib import Path

from hive.serve import index_build
from hive.serve.config import get_settings


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        prog="hive index build",
        description="Write one read-only SQLite file over the cards, database objects and "
                    "records of a corpus. Each option defaults to the setting of hive serve. "
                    "The file holds client text when there are clients, so protect it as "
                    "CLIENTS_DIR.")
    ap.add_argument("--concepts", metavar="DIR", help="the concept cards (CONCEPTS_DIR)")
    ap.add_argument("--clients", metavar="DIR", help="the client folders (CLIENTS_DIR)")
    ap.add_argument("--records", metavar="DIR", help="the shared records (RECORDS_DIR)")
    ap.add_argument("--out", metavar="FILE", help="the index file to write (INDEX_PATH)")
    args = ap.parse_args(argv)
    settings = get_settings()

    def given(option: str | None, setting: str) -> str:
        # An option that is given and empty stays empty: it turns the setting off.
        return setting if option is None else option

    out = given(args.out, settings.index_path).strip()
    if not out:
        raise SystemExit("no output file: pass --out or set INDEX_PATH")
    target = Path(out).expanduser()
    counts = index_build.build(target, given(args.concepts, settings.concepts_dir),
                               given(args.clients, settings.clients_dir),
                               given(args.records, settings.records_dir))
    print(index_build.summary(target, counts))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
