"""Write the search index of a corpus: one SQLite file, the same bytes for the same corpus.

It parses the folders with the code that `hive serve` parses them with, and stores what that code
made. The file holds client text when CLIENTS_DIR is set, so it needs the care the corpus needs.
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
from collections import Counter
from collections.abc import Iterator, Sequence
from contextlib import closing
from pathlib import Path
from typing import NamedTuple

from hive.core.corpus import require_dir
from hive.gen.exact_index import normalize_identifier
from hive.gen.records import (
    DIAGRAM,
    DOC,
    ROWS,
    TEXT,
    Location,
    Root,
    Version,
    locations,
    newest,
    require_shared_records,
)
from hive.serve import dbobjects, records, resolver, search_index


class _Source(NamedTuple):
    scope: str
    path: str
    file: Path


class _Held:
    """A version of a record and the root it stands under. `newest` orders it as a `Version`."""

    def __init__(self, location: Location):
        self.root = location.root
        self.read = Version(location)
        self.version, self.header = self.read.version, self.read.header


def _is_index(path: Path) -> bool:
    with path.open("rb") as handle:
        header = handle.read(100)
    return (header.startswith(b"SQLite format 3\x00")
            and int.from_bytes(header[68:72], "big") == search_index.APPLICATION_ID)


def _record(conn: sqlite3.Connection, source: _Source) -> None:
    conn.execute("INSERT INTO source VALUES (?, ?, ?, ?)",
                 (source.scope, source.path, source.file.stat().st_size,
                  search_index.sha256_of(source.file)))


# -- cards ------------------------------------------------------------------------------------

def _cards(conn: sqlite3.Connection, concepts: Path, clients: Path | None,
           sources: list[_Source]) -> int:
    doc = 0
    files = search_index.card_sources(concepts, clients)
    for name, path in files.items():
        scope, _, relative = name.partition("/")
        source = _Source(scope, relative, path)
        _record(conn, source)
        sources.append(source)
    for card in resolver.card_files(concepts, clients):
        read = resolver.read_row(card)
        if isinstance(read, resolver.UnreadableCard):
            resolver.log_unreadable(read)
            conn.execute("INSERT INTO unreadable VALUES (?, ?, ?)",
                         (read.client, read.id, read.reason))
            continue
        row, tokens, identifiers = read
        doc += 1
        row["_cited_records"] = sorted(row["_cited_records"])
        conn.execute("INSERT INTO card VALUES (?, ?, ?, ?, ?)",
                     (doc, card.client, card.id, len(tokens), search_index.dump_value(row)))
        conn.execute("INSERT INTO card_body (rowid, body) VALUES (?, ?)", (doc, " ".join(tokens)))
        conn.executemany("INSERT INTO card_ident VALUES (?, ?)",
                         [(token, doc) for token in _normalized(identifiers)])
    return doc


def _normalized(identifiers) -> list[str]:
    return sorted({token for raw in identifiers if (token := normalize_identifier(raw))})


# -- entries ----------------------------------------------------------------------------------

def _entries(conn: sqlite3.Connection, index: dbobjects.Index,
             identifiers: Sequence[frozenset[str]], group: int, head_len: int,
             first: int) -> int:
    """Write the rows and postings of `index` as entries numbered from `first`, and return the
    number after the last. `head_len` is how much of a row a filter and the sort key read."""
    words: list[tuple[list[str], ...]] = [([], [], [], []) for _ in index.rows]
    for column, postings in enumerate((index.name, index.raw_name, index.tag, index.desc)):
        for word in sorted(postings):
            for number in postings[word]:
                words[number][column].append(word)
    for number, row in enumerate(index.rows):
        num = first + number
        conn.execute("INSERT INTO entry VALUES (?, ?, ?, ?, ?)",
                     (num, group, index.name_len[number], search_index.dump_value(row[:head_len]),
                      search_index.dump_value(row[head_len:])))
        conn.execute("INSERT INTO entry_words (rowid, name, raw_name, tag, description) "
                     "VALUES (?, ?, ?, ?, ?)", (num, *(" ".join(found) for found in words[number])))
        if identifiers:
            conn.executemany("INSERT INTO entry_ident VALUES (?, ?)",
                             [(token, num) for token in _normalized(identifiers[number])])
    conn.executemany("INSERT OR IGNORE INTO raw_word VALUES (?)",
                     [(word,) for word in sorted(index.raw_name)])
    return first + len(index.rows)


def _db_objects(conn: sqlite3.Connection, concepts: Path, sources: list[_Source]) -> int:
    for name, path in search_index.db_sources(concepts).items():
        source = _Source("db", name.removeprefix("db/"), path)
        _record(conn, source)
        sources.append(source)
    index = dbobjects._build(dbobjects._manifests(concepts))
    # A head is id, kind, module and product.
    return _entries(conn, index, (), search_index.DB_GROUP, 4, 1)


def _contexts(roots: Sequence[Root]) -> Iterator[set[Root]]:
    """The sets of roots that a search reads: the shared ones, one client's, and both."""
    shared = {root for root in roots if root.client is None}
    yield shared
    for root in roots:
        if root.client is not None:
            yield {root}
            yield shared | {root}


def _records(conn: sqlite3.Connection, roots: Sequence[Root], first: int,
             sources: list[_Source]) -> tuple[int, int]:
    versions: dict[tuple[str, str], list[_Held]] = {}
    headers: dict[Path, _Source] = {}
    for root in roots:
        conn.execute("INSERT INTO root VALUES (?)", (search_index.root_key(root),))
        for location in locations(root):
            source = _source(location.root, location.path)
            _record(conn, source)
            headers[location.path] = source
            item = _Held(location)
            versions.setdefault((location.kind, item.read.record), []).append(item)
    sources.extend(headers.values())

    num, group, indexed = first, search_index.DB_GROUP, 0
    for (kind, record), held in sorted(versions.items()):
        live: set[int] = set()
        for context in _contexts(roots):
            inside = [item for item in held if item.root in context]
            if inside:
                live.update(id(item) for item in newest(inside))
        for item in held:
            group += 1
            index = dbobjects.Index()
            identifiers: list[frozenset[str]] = []
            if id(item) in live:
                indexed += 1
                _record_content(conn, item.read, sources)
                for row, names, tags, text, found in records._version_entries(item.read):
                    index.add_entry(row, names, tags, text, identifiers_in_description=True)
                    identifiers.append(found)
            conn.execute("INSERT INTO version VALUES (?, ?, ?, ?, ?, ?, ?)",
                         (group, search_index.root_key(item.root), kind, record, item.version,
                          str(item.header.get("extracted") or ""),
                          len(index.rows) if id(item) in live else search_index.NOT_INDEXED))
            # A head is cite, element, kind, record, version and client.
            num = _entries(conn, index, identifiers, group, 6, num)
    return indexed, num - first


def _source(root: Root, path: Path) -> _Source:
    scope = search_index.record_scope(search_index.root_key(root))
    return _Source(scope, path.relative_to(root.path).as_posix(), path)


def _record_content(conn: sqlite3.Connection, version: Version,
                    sources: list[_Source]) -> None:
    """Note the files beside the header that the entries of a version are read from."""
    location = version.location
    names: list[str] = []
    if version.kind == DOC:
        names = [TEXT, ROWS]
    elif version.kind != DIAGRAM and not records._is_bulk_table(version):
        names = [ROWS]
    for name in names:
        file = location.path.with_name(name)
        source = _source(location.root, file)
        try:
            _record(conn, source)
        except OSError as error:
            raise version._broken(file, type(error).__name__) from error
        sources.append(source)


# -- the file ---------------------------------------------------------------------------------

def _write(path: Path, concepts: Path, clients: Path | None, records_dir: str) -> Counter[str]:
    sources: list[_Source] = []
    counts: Counter[str] = Counter()
    with closing(sqlite3.connect(path)) as conn:
        # Nothing reads this file before it is complete and renamed, so it needs no journal.
        conn.executescript("PRAGMA page_size = 4096; PRAGMA journal_mode = OFF; "
                           "PRAGMA synchronous = OFF;")
        conn.execute(f"PRAGMA application_id = {search_index.APPLICATION_ID}")
        try:
            conn.executescript(search_index.SCHEMA)
        except sqlite3.OperationalError as error:
            raise SystemExit(f"this Python's SQLite cannot build the index: {error}") from None
        counts["cards"] = _cards(conn, concepts, clients, sources)
        first = _db_objects(conn, concepts, sources)
        counts["database objects"] = first - 1
        counts["record versions"], counts["record entries"] = _records(
            conn, search_index.all_roots(records_dir, clients), first, sources)
        conn.executemany("INSERT INTO meta VALUES (?, ?)",
                         [("db_entries", str(counts["database objects"])),
                          ("engine", search_index.engine_fingerprint()),
                          ("format", search_index.FORMAT)])
        conn.execute("INSERT INTO card_body (card_body) VALUES ('optimize')")
        conn.execute("INSERT INTO entry_words (entry_words) VALUES ('optimize')")
        conn.commit()
        stored = {(scope, name): sha for scope, name, sha in conn.execute(
            "SELECT scope, path, sha256 FROM source")}
        conn.execute("VACUUM")
    # Each file was hashed before it was parsed. One that differs now was written meanwhile, and
    # the index could hold either content.
    for source in sources:
        if search_index.sha256_of(source.file) != stored[source.scope, source.path]:
            raise SystemExit(f"{source.file} changed while the index was built; build it again")
    counts["files"] = len(sources)
    return counts


def build(out: Path, concepts_dir: str, clients_dir: str = "",
          records_dir: str = "") -> Counter[str]:
    """Build the index of these folders at `out`, replacing an index that is there. Returns what
    it holds."""
    concepts = require_dir(concepts_dir, setting="CONCEPTS_DIR", what="the cards to index")
    clients = (require_dir(clients_dir, setting="CLIENTS_DIR", what="the client cards to index")
               if clients_dir.strip() else None)
    try:
        require_shared_records(records_dir)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    if out.exists() and not (out.is_file() and _is_index(out)):
        raise SystemExit(f"--out {out} exists and is not a Hive search index; it is left alone")
    if not out.parent.is_dir():
        raise SystemExit(f"--out {out}: its folder does not exist")

    # Renamed into place, so that a server reading the old file keeps reading all of it.
    with tempfile.TemporaryDirectory(prefix=f".{out.name}.", dir=out.parent) as work:
        built = Path(work) / out.name
        counts = _write(built, concepts, clients, records_dir)
        os.replace(built, out)
    return counts


def summary(out: Path, counts: Counter[str]) -> str:
    held = json.dumps({name: counts[name] for name in (
        "cards", "database objects", "record versions", "record entries", "files")})
    return f"wrote {out}: {held}"
