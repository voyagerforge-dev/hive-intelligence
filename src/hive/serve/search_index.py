"""The search index: one SQLite file that `hive index build` writes and `hive serve` only reads.

It holds what the server otherwise parses out of the folders while it runs: the metadata rows of
the cards with their body terms and exact identifiers, the database objects, and the searchable
elements of the records. FTS5 is the inverted index. There are no vectors and no embeddings.

The index changes where the words come from and nothing else. Scoping by client, product, date and
kind, and the scoring, stay the code that serves without an index, so both give the same answers.

A part of the index is used only while the folders it was built from still hold the same files, by
name, size and SHA-256. Otherwise that part is answered from the folders, as with no index, and the
log says why.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import sqlite3
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple
from urllib.parse import quote

import yaml

from hive.core.corpus import within
from hive.gen.exact_index import (
    extract_exact_identifiers,
    normalize_identifier,
    smoothed_idf,
)
from hive.gen.records import Root, locations, newest, parse_id, record_roots
from hive.serve import dbobjects, records, resolver
from hive.serve.ranking import tokenize

logger = logging.getLogger(__name__)

# In the file's header, so that a build never overwrites a file that is something else.
APPLICATION_ID = 0x68697665  # "hive"
FORMAT = "2"
DB_GROUP = 0
# The entry count of a record version that no context of the build searched.
NOT_INDEXED = -1

# The vocabulary tables give the postings of one word. `ascii` splits the text the build joins with
# spaces at those spaces only, so a term in the file is a term of Hive's own tokenizer.
SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE source (scope TEXT NOT NULL, path TEXT NOT NULL, size INTEGER NOT NULL,
                     sha256 BLOB NOT NULL, PRIMARY KEY (scope, path)) WITHOUT ROWID;

CREATE TABLE card (doc INTEGER PRIMARY KEY, client TEXT, id TEXT NOT NULL,
                   body_len INTEGER NOT NULL, row TEXT NOT NULL);
CREATE VIRTUAL TABLE card_body USING fts5 (body, content='', tokenize='ascii');
CREATE VIRTUAL TABLE card_term USING fts5vocab (card_body, 'instance');
CREATE TABLE card_ident (token TEXT NOT NULL, doc INTEGER NOT NULL,
                         PRIMARY KEY (token, doc)) WITHOUT ROWID;

CREATE TABLE unreadable (client TEXT, id TEXT NOT NULL, reason TEXT NOT NULL);

CREATE TABLE root (key TEXT PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE version (grp INTEGER PRIMARY KEY, root TEXT NOT NULL, kind TEXT NOT NULL,
                      record TEXT NOT NULL, version TEXT NOT NULL, extracted TEXT NOT NULL,
                      entries INTEGER NOT NULL);
CREATE TABLE entry (num INTEGER PRIMARY KEY, grp INTEGER NOT NULL, name_len INTEGER NOT NULL,
                    head TEXT NOT NULL, tail TEXT NOT NULL);
CREATE VIRTUAL TABLE entry_words USING fts5 (
    name, raw_name, tag, description, content='', tokenize='ascii', detail=column);
CREATE VIRTUAL TABLE entry_term USING fts5vocab (entry_words, 'instance');
CREATE TABLE entry_ident (token TEXT NOT NULL, num INTEGER NOT NULL,
                          PRIMARY KEY (token, num)) WITHOUT ROWID;
CREATE TABLE raw_word (word TEXT PRIMARY KEY) WITHOUT ROWID;
"""

_PACKAGE = Path(__file__).resolve().parents[1]
# The modules that decide what a build puts in the file and how serving reads it.
_CODE = ("core/corpus.py", "gen/exact_index.py", "gen/links.py", "gen/records.py",
         "serve/dbobjects.py", "serve/index_build.py", "serve/ranking.py", "serve/records.py",
         "serve/resolver.py", "serve/search_index.py")


@lru_cache(maxsize=1)
def engine_fingerprint() -> str:
    """What must be equal in the build and in the server for the file to mean the same to both."""
    digest = hashlib.sha256(f"{unicodedata.unidata_version}\0{yaml.__version__}\0".encode())
    for name in _CODE:
        digest.update((_PACKAGE / name).read_bytes())
    return digest.hexdigest()


# -- values -----------------------------------------------------------------------------------

def _encode(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        if all(isinstance(key, str) and not key.startswith("$") for key in value):
            return {key: _encode(item) for key, item in value.items()}
        return {"$map": [[_encode(key), _encode(item)] for key, item in value.items()]}
    if isinstance(value, (list, tuple)):
        return [_encode(item) for item in value]
    if isinstance(value, datetime):
        return {"$time": value.isoformat()}
    if isinstance(value, date):
        return {"$date": value.isoformat()}
    if isinstance(value, (set, frozenset)):
        return {"$set": sorted((_encode(item) for item in value), key=repr)}
    if isinstance(value, bytes):
        return {"$bytes": base64.b64encode(value).decode("ascii")}
    raise ValueError(f"cannot index a value of type {type(value).__name__}")


_DECODERS: dict[str, Callable[[Any], Any]] = {
    "$map": lambda pairs: {key: item for key, item in pairs},
    "$time": datetime.fromisoformat,
    "$date": date.fromisoformat,
    "$set": set,
    "$bytes": base64.b64decode,
}


def _decode(found: dict) -> Any:
    if len(found) == 1:
        (key, value), = found.items()
        if key in _DECODERS:
            return _DECODERS[key](value)
    return found


def dump_value(value: Any) -> str:
    """A frontmatter or record value as text that `load_value` reads back with the same types."""
    return json.dumps(_encode(value), ensure_ascii=False, separators=(",", ":"))


def load_value(text: str) -> Any:
    return json.loads(text, object_hook=_decode)


# -- the files an index is built from ---------------------------------------------------------

def sha256_of(path: Path) -> bytes:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").digest()


def card_sources(concepts_dir, clients_dir) -> dict[str, Path]:
    """`<scope>/<path>` of every card file, as `load_index` reads them."""
    concepts = Path(concepts_dir)
    clients = resolver.clients_base(clients_dir)
    found: dict[str, Path] = {}
    for card in resolver.card_files(concepts_dir, clients_dir):
        if card.client is None:
            found[f"concepts/{card.path.relative_to(concepts).as_posix()}"] = card.path
        elif clients is not None:
            found[f"clients/{card.path.relative_to(clients).as_posix()}"] = card.path
    return found


def db_sources(concepts_dir) -> dict[str, Path]:
    concepts = Path(concepts_dir)
    return {f"db/{path.relative_to(concepts).as_posix()}": path
            for path in dbobjects._manifests(concepts_dir)}


def all_roots(records_dir, clients_dir) -> list[Root]:
    """Every record folder of the corpus, shared first: the order a context reads them in."""
    roots = record_roots(records_dir, "", client=None)
    clients = resolver.clients_base(clients_dir)
    if clients is not None and clients.is_dir():
        for folder in sorted(clients.iterdir()):
            roots += [root for root in record_roots("", clients, client=folder.name)
                      if root.client is not None]
    return roots


def root_key(root: Root) -> str:
    return f"shared/{root.path.name}" if root.client is None else f"client/{root.client}"


def record_scope(key: str) -> str:
    return f"records:{key}"


def _context(roots: Sequence[Root]) -> str:
    client = next((root.client for root in roots if root.client is not None), None)
    return "shared records" if client is None else f"records with client {client}"


def _inside(root: Root, relative: str) -> Path:
    path = root.path / relative
    if not within(path, root.path):
        raise _Stale(f"{relative} leads out of its record folder")
    return path


# -- reading ----------------------------------------------------------------------------------

class _Unusable(Exception):
    """The file cannot serve any part."""


class _Stale(Exception):
    """The folders behind one part no longer hold what the build read."""


class _Version(NamedTuple):
    """A version of a record, with what `gen.records.newest` orders it by."""
    kind: str
    record: str
    version: str
    header: Mapping[str, str]
    grp: int
    entries: int


class _Verdict(NamedTuple):
    checked: float
    signature: Hashable
    reason: str | None


class _CardIdentifiers:
    """The `lookup` of the cards' `ExactIdentifierIndex`, which is all that ranking asks of it,
    holding only the identifiers of the query."""

    def __init__(self, owners: Mapping[str, frozenset[str]]):
        self._owners = owners

    def lookup(self, identifier: str) -> frozenset[str]:
        return self._owners.get(normalize_identifier(identifier), frozenset())


class _Generation:
    """One index file as it was when it was opened, and what has been learnt about it."""

    def __init__(self, path: Path):
        # `immutable`: a build puts a new file in place of the old one and never writes into it,
        # and this is what lets the file be read where nothing can be written beside it.
        self.conn = sqlite3.connect(f"file:{quote(str(path.resolve()))}?mode=ro&immutable=1",
                                    uri=True, check_same_thread=False)
        try:
            self._load()
        except BaseException:
            self.conn.close()
            raise

    def _load(self) -> None:
        if self.conn.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
            raise _Unusable("it is not a Hive search index")
        meta = dict(self.conn.execute("SELECT key, value FROM meta"))
        if meta.get("format") != FORMAT or meta.get("engine") != engine_fingerprint():
            raise _Unusable("another version of Hive built it; run `hive index build` again")
        self.sources: dict[str, dict[str, tuple[int, bytes]]] = {}
        for scope, path, size, sha in self.conn.execute(
                "SELECT scope, path, size, sha256 FROM source"):
            self.sources.setdefault(scope, {})[path] = (size, sha)
        self.versions: dict[str, list[_Version]] = {
            key: [] for key, in self.conn.execute("SELECT key FROM root")}
        for grp, key, kind, record, version, extracted, entries in self.conn.execute(
                "SELECT grp, root, kind, record, version, extracted, entries "
                "FROM version ORDER BY grp"):
            self.versions[key].append(
                _Version(kind, record, version, {"extracted": extracted}, grp, entries))
        self.unreadable = [
            resolver.UnreadableCard(card_id, client, reason) for client, card_id, reason
            in self.conn.execute("SELECT client, id, reason FROM unreadable ORDER BY rowid")]
        self.db_entries = int(meta["db_entries"])
        self.verdicts: dict[Hashable, _Verdict] = {}
        self._hashes: dict[Path, tuple[tuple[int, int], bytes]] = {}
        self._cards: list[tuple[int, str | None, int, dict]] | None = None
        self._raw_words: list[str] | None = None

    def differs(self, files: Mapping[str, Path],
                expected: Mapping[str, tuple[int, bytes]]) -> str | None:
        """Why `files` are not the files the build read, or None. A file is hashed once for each
        size and modification time it is seen with."""
        if files.keys() != expected.keys():
            added = sorted(files.keys() - expected.keys())
            removed = sorted(expected.keys() - files.keys())
            name = (added or removed)[0]
            return (f"{name} is {'not in the index' if added else 'gone'} "
                    f"({len(added)} files added, {len(removed)} removed since the build)")
        for name, path in files.items():
            size, sha = expected[name]
            try:
                stat = path.stat()
                if stat.st_size != size:
                    return f"{name} changed since the build"
                stamp = (stat.st_mtime_ns, stat.st_size)
                held = self._hashes.get(path)
                if held is None or held[0] != stamp:
                    held = self._hashes[path] = (stamp, sha256_of(path))
            except FileNotFoundError:
                return f"{name} is gone since the build"
            if held[1] != sha:
                return f"{name} changed since the build"
        return None

    def require(self, key: Hashable, signature: Hashable, check: Callable[[], str | None]) -> None:
        """Raise `_Stale` unless `check` passed for the files that have this signature."""
        held = self.verdicts.get(key)
        if held is None or held.signature != signature:
            held = _Verdict(time.monotonic(), signature, check())
        else:
            held = held._replace(checked=time.monotonic())
        self.verdicts[key] = held
        if held.reason is not None:
            raise _Stale(held.reason)

    # -- cards --------------------------------------------------------------------------------

    def require_cards(self, concepts_dir, clients_dir) -> None:
        clients = resolver.clients_base(clients_dir)

        def check() -> str | None:
            expected = {f"{scope}/{path}": held
                        for scope in ("concepts", *(["clients"] if clients is not None else []))
                        for path, held in self.sources.get(scope, {}).items()}
            return self.differs(card_sources(concepts_dir, clients_dir), expected)

        self.require(("cards", str(concepts_dir), str(clients)),
                     resolver._tree_fingerprint(concepts_dir, clients_dir), check)
        resolver.note_unreadable(concepts_dir, clients_dir, self.unreadable)

    def card_rows(self) -> list[tuple[int, str | None, int, dict]]:
        if self._cards is None:
            rows = []
            for doc, client, body_len, text in self.conn.execute(
                    "SELECT doc, client, body_len, row FROM card ORDER BY doc"):
                row = load_value(text)
                row["_cited_records"] = frozenset(row["_cited_records"])
                rows.append((doc, client, body_len, row))
            self._cards = rows
        return self._cards

    def cards(self, clients: bool, query: str) -> list[dict]:
        """The rows of `load_index`, holding of each body only what `query` asks for."""
        counts: dict[int, dict[str, int]] = {}
        for term in set(tokenize(query)):
            for doc, count in self.conn.execute(
                    "SELECT doc, COUNT(*) FROM card_term WHERE term = ? GROUP BY doc", (term,)):
                counts.setdefault(doc, {})[term] = count
        scope = "" if clients else " AND card.client IS NULL"
        owners = {}
        for token in {normalize_identifier(raw) for raw in extract_exact_identifiers(query)}:
            owners[token] = frozenset(card_id for card_id, in self.conn.execute(
                "SELECT card.id FROM card_ident JOIN card USING (doc) "
                f"WHERE card_ident.token = ?{scope}", (token,)))
        exact = _CardIdentifiers(owners)
        rows = []
        for doc, client, body_len, row in self.card_rows():
            if client is not None and not clients:
                continue
            held = Counter(counts.get(doc, {}))
            rows.append({**row, "_body_terms": frozenset(held),
                         "_body_tf": MappingProxyType(held), "_body_len": body_len,
                         "_exact_index": exact})
        return rows

    # -- database objects and records ---------------------------------------------------------

    def require_db(self, concepts_dir) -> None:
        manifests = dbobjects._manifests(concepts_dir)
        self.require(("db", str(concepts_dir)), dbobjects._signature(manifests),
                     lambda: self.differs(db_sources(concepts_dir),
                                          {f"db/{path}": held for path, held
                                           in self.sources.get("db", {}).items()}))

    def require_records(self, roots: Sequence[Root]) -> None:
        for root in roots:
            self._require_root(root)

    def _require_root(self, root: Root) -> None:
        key = root_key(root)
        held = self.verdicts.get(("records", str(root.path), key))
        # The files of a record tree are stat-ed no more often than without an index.
        if held and time.monotonic() - held.checked < records.DEFAULT_STAT_TTL_SECONDS:
            if held.reason is not None:
                raise _Stale(held.reason)
            return
        if key not in self.versions:
            raise _Stale(f"the record folder {key} is not in the index")
        expected = self.sources.get(record_scope(key), {})
        found = {location.path.relative_to(root.path).as_posix()
                 for location in locations(root)}
        signature: list[tuple] = [tuple(sorted(found))]
        for name in expected:
            try:
                stat = (root.path / name).stat()
            except OSError:
                signature.append((name, 0, -1))
            else:
                signature.append((name, stat.st_mtime_ns, stat.st_size))

        def check() -> str | None:
            # A record is the file of its header or diagram, the only .yaml the build reads.
            listed = {name for name in expected if name.endswith(".yaml")}
            files = {f"{key}/{name}": _inside(root, name)
                     for name in expected.keys() | found if name in found or name not in listed}
            return self.differs(files, {f"{key}/{name}": expected[name] for name in expected})

        self.require(("records", str(root.path), key), tuple(signature), check)

    def live(self, roots: Sequence[Root]) -> list[_Version]:
        """The versions that `find_records` searches in a context of these roots."""
        held: dict[tuple[str, str], list[_Version]] = {}
        for root in roots:
            for version in self.versions[root_key(root)]:
                held.setdefault((version.kind, version.record), []).append(version)
        found = [version for versions in held.values() for version in newest(versions)]
        # A shared folder that outranked this version at the build can be gone since.
        if any(version.entries == NOT_INDEXED for version in found):
            raise _Stale("the newest version of a record was not the newest at the build")
        return found

    def raw_words(self) -> list[str]:
        if self._raw_words is None:
            self._raw_words = [word for word, in self.conn.execute(
                "SELECT word FROM raw_word ORDER BY word")]
        return self._raw_words


class _Column(Mapping[str, list[int]]):
    """One field's postings, as `dbobjects.Index` holds them."""

    def __init__(self, entries: Entries, column: str):
        self._entries, self._column = entries, column

    def __getitem__(self, word: str) -> list[int]:
        return self._entries.postings(word).get(self._column, [])

    def __iter__(self):
        return iter(self._entries.name_vocab)

    def __len__(self) -> int:
        return len(self._entries.name_vocab)


class _DocFreq:
    def __init__(self, entries: Entries):
        self._entries = entries

    def get(self, word: str, default: int = 0) -> int:
        postings = self._entries.postings(word)
        found = {number for column in ("name", "tag", "description")
                 for number in postings.get(column, ())}
        return len(found) or default


class EntryIdentifiers:
    """`ExactIdentifierIndex` over the entries of one context."""

    def __init__(self, entries: Entries):
        self._entries = entries

    def lookup(self, identifier: str) -> frozenset[int]:
        token = normalize_identifier(identifier)
        return frozenset(number for number, grp in self._entries.conn.execute(
            "SELECT num, grp FROM entry_ident JOIN entry USING (num) WHERE token = ?", (token,))
            if grp in self._entries.groups) if token else frozenset()

    def idf(self, identifier: str) -> float:
        return smoothed_idf(len(self._entries), len(self.lookup(identifier)))


class Entries:
    """What `dbobjects.rank` reads of a `dbobjects.Index`, for the entries of `groups` alone.
    It lives for one search."""

    def __init__(self, generation: _Generation, groups: frozenset[int], total: int):
        self.conn, self.groups = generation.conn, groups
        self._generation, self._total = generation, total
        self._postings: dict[str, dict[str, list[int]]] = {}
        self.name_len: dict[int, int] = {}
        self.name = _Column(self, "name")
        self.raw_name = _Column(self, "raw_name")
        self.tag = _Column(self, "tag")
        self.desc = _Column(self, "description")
        self.doc_freq = _DocFreq(self)
        self.exact = EntryIdentifiers(self)

    def __len__(self) -> int:
        return self._total

    @property
    def name_vocab(self) -> list[str]:
        return self._generation.raw_words()

    def postings(self, word: str) -> dict[str, list[int]]:
        held = self._postings.get(word)
        if held is None:
            held = self._postings[word] = {}
            for number, column, grp, name_len in self.conn.execute(
                    "SELECT entry.num, entry_term.col, entry.grp, entry.name_len "
                    "FROM entry_term JOIN entry ON entry.num = entry_term.doc "
                    "WHERE entry_term.term = ?", (word,)):
                if grp in self.groups:
                    held.setdefault(column, []).append(number)
                    self.name_len[number] = name_len
        return held

    def _rows(self, columns: str, numbers: Iterable[int]) -> Iterable[tuple]:
        return self.conn.execute(
            f"SELECT num, {columns} FROM entry WHERE num IN (SELECT value FROM json_each(?))",
            (json.dumps(list(numbers)),))

    def heads(self, numbers: Iterable[int]) -> dict[int, tuple]:
        found = {}
        for number, name_len, head in self._rows("name_len, head", numbers):
            found[number] = tuple(load_value(head))
            self.name_len[number] = name_len
        return found

    def full(self, numbers: Iterable[int]) -> list[tuple]:
        wanted = list(numbers)
        found = {number: tuple(load_value(head) + load_value(tail))
                 for number, head, tail in self._rows("head, tail", wanted)}
        return [found[number] for number in wanted]


def _cards_part(clients_dir) -> str:
    """The REST door reads no client cards, so what it finds says nothing of theirs."""
    return "shared cards" if resolver.clients_base(clients_dir) is None else "cards"


class SearchIndex:
    """The index file that INDEX_PATH names, as one server reads it. A file put in its place is
    taken up at the next search.

    Each question returns None when the file or that part of it cannot answer, and the caller
    then reads the folders."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._generation: _Generation | None = None
        self._stamp: tuple | None = None
        self._reported: dict[str, str] = {}

    def _report(self, part: str, reason: str) -> None:
        if self._reported.get(part) != reason:
            self._reported[part] = reason
            logger.warning("search index %s is not used for %s: %s. Searching the folders.",
                           self.path, part, reason)

    def _recovered(self, part: str) -> None:
        if self._reported.pop(part, None) is not None:
            logger.info("search index %s is used again for %s", self.path, part)

    def _drop(self) -> None:
        if self._generation is not None:
            self._generation.conn.close()
        self._generation = self._stamp = None

    def _current(self) -> _Generation | None:
        try:
            stat = self.path.stat()
        except OSError as error:
            self._drop()
            self._report("any search", f"it cannot be read ({type(error).__name__})")
            return None
        stamp = (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)
        if stamp != self._stamp:
            self._drop()
            self._stamp = stamp
            try:
                self._generation = _Generation(self.path)
            except (_Unusable, OSError, sqlite3.Error, ValueError, KeyError) as error:
                self._report("any search", str(error))
            else:
                self._recovered("any search")
        return self._generation

    def _use[T](self, part: str, read: Callable[[_Generation], T]) -> T | None:
        with self._lock:
            generation = self._current()
            if generation is None:
                return None
            try:
                found = read(generation)
            except _Stale as stale:
                self._report(part, str(stale))
                return None
            except (sqlite3.Error, OSError, ValueError, KeyError) as error:
                self._report(part, f"{type(error).__name__}: {error}")
                return None
            self._recovered(part)
            return found

    def cards(self, concepts_dir, clients_dir, query: str = "") -> list[dict] | None:
        """What `load_index` returns, as far as `query` needs it, or None."""
        def read(generation: _Generation) -> list[dict]:
            generation.require_cards(concepts_dir, clients_dir)
            return generation.cards(resolver.clients_base(clients_dir) is not None, query)
        return self._use(_cards_part(clients_dir), read)

    def db_objects[T](self, concepts_dir, search: Callable[[Entries], T]) -> T | None:
        def read(generation: _Generation) -> T:
            generation.require_db(concepts_dir)
            return search(Entries(generation, frozenset({DB_GROUP}), generation.db_entries))
        return self._use("database objects", read)

    def records[T](self, roots: Sequence[Root], search: Callable[[Entries], T]) -> T | None:
        """`search` over the records that a context of `roots` searches."""
        def read(generation: _Generation) -> T:
            generation.require_records(roots)
            live = generation.live(roots)
            return search(Entries(generation, frozenset(v.grp for v in live),
                                  sum(v.entries for v in live)))
        return self._use(_context(roots), read)

    def cited_identifiers(self, roots: Sequence[Root], record_ids: set[str],
                          asked: frozenset[str]) -> dict[str, frozenset[str]] | None:
        """{cited record: those of the `asked` identifiers that its newest version under `roots`
        holds}."""
        def read(generation: _Generation) -> dict[str, frozenset[str]]:
            generation.require_records(roots)
            cited = {}
            for record_id in record_ids:
                parsed = parse_id(f"{record_id}@_")
                if parsed is not None and parsed.record == record_id:
                    cited[parsed.kind, record_id] = record_id
            groups = {v.grp: cited[v.kind, v.record] for v in generation.live(roots)
                      if (v.kind, v.record) in cited}
            held: dict[str, set[str]] = {}
            # CROSS JOIN keeps this order, so that the tokens are looked up and no table scanned.
            for token, grp in generation.conn.execute(
                    "SELECT entry_ident.token, entry.grp FROM entry_ident "
                    "CROSS JOIN entry ON entry.num = entry_ident.num "
                    "WHERE entry_ident.token IN (SELECT value FROM json_each(?))",
                    (json.dumps(sorted({normalize_identifier(raw) for raw in asked})),)):
                if grp in groups:
                    held.setdefault(groups[grp], set()).add(token)
            return {record_id: frozenset(tokens) for record_id, tokens in held.items()}
        return self._use(f"cited {_context(roots)}", read)

    def verify(self, concepts_dir, clients_dir, records_dir) -> set[str]:
        """Check the cards, database objects and shared records against the folders now, so that
        the first search does not pay for it. A client's records wait for a search that names
        that client. Returns the names of the parts that cannot be used: "cards", "database
        objects" and "shared records"."""
        def cards(generation: _Generation) -> list:
            generation.require_cards(concepts_dir, clients_dir)
            return generation.card_rows()

        stale = set()
        if self._use(_cards_part(clients_dir), cards) is None:
            stale.add("cards")
        if self.db_objects(concepts_dir, lambda _: True) is None:
            stale.add("database objects")
        shared = record_roots(records_dir, "", client=None)
        if shared and self.records(shared, lambda _: True) is None:
            stale.add("shared records")
        return stale


def require_index(value: str, *, setting: str = "INDEX_PATH") -> SearchIndex | None:
    """The index that INDEX_PATH names, or None when it is empty. A path that names no file is
    refused: a server started on a mistyped path would search the folders and look healthy."""
    given = value.strip()
    if not given:
        return None
    path = Path(given).expanduser()
    if not path.is_file():
        raise SystemExit(f"{setting}={value} is not a file. Build it with `hive index build`, "
                         f"or leave {setting} empty to search the folders.")
    return SearchIndex(path)


def load_cards(concepts_dir, clients_dir, prebuilt: SearchIndex | None,
               query: str = "") -> list[dict]:
    """The card rows to search or list for `query`: from the index when it can give them, else
    `load_index`."""
    if prebuilt is not None:
        rows = prebuilt.cards(concepts_dir, clients_dir, query)
        if rows is not None:
            return rows
    return resolver.load_index(concepts_dir, clients_dir)
