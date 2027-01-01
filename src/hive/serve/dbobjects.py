"""LLM-free keyword search over per-product database-object manifests.

The parser (hive-dbparse) emits one manifest per product at
`concepts/<product>/db/manifest.jsonl`, one JSON object per line with
{id, kind, module, product, title, description, tags}. These rows are excluded
from the concept index (they're schema-level, not narrative cards), so this
module + the `find_db_objects` MCP tool is the only path back to them.

No embeddings, no network, no model call.

Two things matter here, and both are judged against large manifests.

**Ranking.** The scorer used to count how many raw whitespace-split query tokens appeared as
*substrings* of a row's joined text. For a natural-language question that is close to noise:
`in`, `is`, `or`, `an` and `at?` are substrings of nearly every long description, so a row
scored by how long its description was, and the tie went to the alphabetically first id. A
natural-language question about serialised parts ranked long-description callouts (ids beginning
`aux-svcs`) above the schema objects that answer it. The scorer now

* tokenises query and row the same way as `find_concepts` (`ranking.tokenize`: letters and
  digits, stopwords dropped, punctuation never stuck to a word) and splits identifiers on
  camelCase and underscores, so `SerialTrackingMode` is `serial tracking mode` and the
  whole lowercase name too;
* reduces words to a light stem (`serialised`, `serialized`, `serial` and `serials` meet);
* weighs a hit by where it is (title or name, then tags, then description) and by how rare the
  word is across the manifest (inverse document frequency), so `serial` outweighs `part`;
* rewards a row that covers more of the question's distinct terms.

What it keeps on purpose is the half-remembered-name door: a query term of four or more
characters still reaches an identifier by a fragment (`alloc` finds `ALLOCATION`, `stag` finds
`STAGING_EVENT`). A fragment is matched against the unstemmed and plural-stripped words of the object
name only, never a description, and it must itself be four or more characters. An exact word hit is
worth far more than a fragment hit, so a fragment only decides the order among rows that have no
exact hit.

**What it can find.** The manifest holds one row per object, and the scorer is kind-agnostic.
A field is found through the description of the object row that holds it; no row names a field
on its own. The scorer alone cannot return a field that no row names; richer field meanings belong
in the corpus's own object descriptions, and this module is the engine part.

**Cost.** The manifest is parsed once per process and held as a compact inverted index; the
file set is stat-ed on every call and the index is rebuilt only when a manifest changes
(mtime, size) or appears or disappears. It used to be read, parsed and held whole on every
call, which cost noticeable time and a large transient allocation, multiplied by every
concurrent user. Building is single-flight, so concurrent first calls parse once.
"""
from __future__ import annotations

import json
import logging
import math
import re
import sys
import threading
from array import array
from collections.abc import Callable, Iterable, Mapping, Sequence
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from hive.serve.ranking import tokenize

if TYPE_CHECKING:
    from hive.serve import search_index

logger = logging.getLogger(__name__)

# Where a word was found, strongest first. A name the question restates is the answer; a word
# only in a long description is weak evidence, which is what the old scorer could not tell.
_W_NAME = 3.0
_W_TAG = 1.5
_W_DESC = 1.0

# A fragment hit (the term inside a longer identifier word) against an exact word hit.
_FRAGMENT = 0.25
# A row whose whole name is the question beats a row that merely contains it: the score is scaled
# between this floor and 1 by the share of the object's name words that the question used.
_PRECISION_FLOOR = 0.7
_MIN_FRAGMENT_LEN = 4   # `id`, `non` or `tag` must be a whole word; only longer terms may be a fragment

# Words of a spoken question that name no database object. `ranking.STOPWORDS` is the shared,
# deliberately small function-word list and `find_concepts` depends on it, so it is extended here
# and only for this door. These are words common in spoken questions that would otherwise cause
# false name hits on unrelated objects or noise (`find`, `non` of `non-serialised`). Domain words
# are never listed: telling `part` from `serial` is the inverse document frequency's job.
_QUESTION_WORDS = frozenset([
    "we", "you", "your", "our", "my", "me", "us", "should", "would", "could", "shall", "may",
    "might", "must", "have", "has", "had", "been", "being", "am", "were", "get", "gets", "find",
    "finding", "determine", "tell", "know", "way", "ways", "about", "any", "also", "than", "so",
    "not", "no", "non", "per", "via", "between", "each", "other", "some", "such", "into",
])


def _terms(text: str | None) -> list[str]:
    return [t for t in tokenize(text) if t not in _QUESTION_WORDS]


_CAMEL = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_RUN = re.compile(r"[^\W_]+")
_SUFFIX = re.compile(r"^(.{4,}?)(?:isation|ization|ising|izing|ised|ized|ing|ise|ize|ed)$")
_IES = re.compile(r"^(.{2,})ies$")
_SIBILANT_ES = re.compile(r"^(.{2,}(?:x|ch|sh|ss))es$")
_PLAIN_S = re.compile(r"^(.{2,}[^su])s$")


_S_PLURALS = {"aliases": "alias", "biases": "bias", "canvases": "canvas", "atlases": "atlas",
              "analyses": "analysis"}
_S_SINGULARS = frozenset(_S_PLURALS.values())


def _singular(word: str) -> str:
    if word in _S_SINGULARS:
        return word
    if word in _S_PLURALS:
        return _S_PLURALS[word]
    match = _IES.match(word)
    if match:
        return match.group(1) + "y"
    for pattern in (_SIBILANT_ES, _PLAIN_S):
        match = pattern.match(word)
        if match:
            return match.group(1)
    return word


def _strip(word: str) -> str:
    """The word without a plural and then a derivational suffix, and nothing else.

    The plural goes first, so `organizations` and `organization` both reach `organ`. A long
    suffix is only stripped when four or more characters remain; a plural when two or three do,
    so `bins`, `lots`, `taxes` and `boxes` meet `bin`, `lot`, `tax` and `box`."""
    word = _singular(word)
    match = _SUFFIX.match(word)
    return match.group(1) if match else word


@lru_cache(maxsize=200_000)
def _stem(word: str) -> str:
    """A deliberately small stemmer: enough that `serialised` and `serial` meet, and no more.

    It is applied to query and rows alike, so the stem only has to be consistent; it is never
    shown. A trailing `e` is dropped when four or more characters remain, so `service` and
    `services`, `status` and `statuses` land on one stem. Cached, because the same words
    recur across many rows."""
    stem = _strip(word)
    return stem[:-1] if stem.endswith("e") and len(stem) > 4 else stem


def _unstemmed(word: str) -> str:
    return word


def _words(text: str, identifier: bool, stem: Callable[[str], str] = _stem) -> frozenset[str]:
    """The searchable words of `text`, stemmed unless `stem` says otherwise.

    With `identifier` set, an identifier is also split on camelCase and kept whole, because
    the object name is what a half-remembered query fragment is matched against."""
    out: set[str] = {stem(token) for token in tokenize(text)}
    if identifier:
        for run in _RUN.findall(text):
            if run.islower() or run.isdigit():
                continue
            parts = [p.lower() for p in _CAMEL.findall(run)]
            if len(parts) > 1:
                out.add(stem(run.lower()))
                out.update(stem(p) for p in parts if len(p) > 1)
    return frozenset(out)


def _slug(row_id: str) -> str:
    """The object name inside an id: its last path segment, without the disambiguating hash
    suffix (`Part_a1b2c3d4~5e6f70` is `Part`). Earlier segments are the product and module,
    which are searched through the filters, not as words."""
    last = row_id.rsplit("/", 1)[-1]
    return re.sub(r"_[0-9a-f]{8}~[0-9a-f]{6}", "", last)


class Index:
    """Rows and an inverted index over them, built once per manifest set. `rank` searches one.
    `hive.serve.records` builds the same index over the corpus records.

    Postings are `array('I')` of row numbers per word and field, not tuples or sets, because
    a manifest can be large and the index must stay a small fraction of the file it came
    from."""

    def __init__(self) -> None:
        self.rows: list[tuple] = []                     # id, kind, module, product, title, description
        self.name: dict[str, array] = {}
        self.raw_name: dict[str, array] = {}            # the same postings under unstemmed and plural-stripped words, for fragments
        self.tag: dict[str, array] = {}
        self.desc: dict[str, array] = {}
        self.name_len = array("H")                      # distinct name words per row, for precision
        self.doc_freq: dict[str, int] = {}
        self._vocab: list[str] | None = None

    def add(self, row: dict) -> None:
        row_id = row.get("id") or ""
        kind, module, product = row.get("kind"), row.get("module"), row.get("product")
        entry = (
            row.get("id"),
            sys.intern(kind) if isinstance(kind, str) else kind,
            sys.intern(module) if isinstance(module, str) else module,
            sys.intern(product) if isinstance(product, str) else product,
            row.get("title"),
            row.get("description"),
        )
        tags = " ".join(t for t in [kind, module, *(row.get("tags") or [])] if isinstance(t, str))
        self.add_entry(entry, [row.get("title") or "", _slug(row_id)], tags,
                       row.get("description") or "")

    def add_entry(self, entry: tuple, names: list[str], tags: str, description: str,
                  identifiers_in_description: bool = False) -> None:
        """Index one row, whose first element is its id, under the words of its name, its tags
        and its description. With `identifiers_in_description`, an identifier of the description
        is also split on camelCase."""
        number = len(self.rows)
        self.rows.append(entry)
        name = frozenset().union(*(_words(text, True) for text in names))
        raw_name = frozenset().union(*(_words(text, True, _unstemmed) for text in names))
        raw_name |= {_strip(word) for word in raw_name}
        self.name_len.append(min(len(name), 65535))
        tag = _words(tags, True) - name
        desc = _words(description, identifiers_in_description) - name - tag
        for words, postings in ((name, self.name), (raw_name, self.raw_name), (tag, self.tag), (desc, self.desc)):
            for word in words:
                found = postings.get(word)
                if found is None:
                    postings[word] = found = array("I")
                found.append(number)
        for word in name | tag | desc:
            self.doc_freq[word] = self.doc_freq.get(word, 0) + 1

    def __len__(self) -> int:
        return len(self.rows)

    def heads(self, numbers: Iterable[int]) -> Sequence[tuple] | Mapping[int, tuple]:
        """The rows of `numbers`, by number, as far as a filter and the sort key read them."""
        return self.rows

    def full(self, numbers: Iterable[int]) -> list[tuple]:
        """The whole rows of `numbers`, in that order."""
        return [self.rows[number] for number in numbers]

    @property
    def name_vocab(self) -> list[str]:
        if self._vocab is None:
            self._vocab = sorted(self.raw_name)
        return self._vocab


def _build(manifests: list[Path]) -> Index:
    index = Index()
    for manifest in manifests:
        with manifest.open(encoding="utf-8") as handle:   # streamed: never the whole file in memory
            for line in handle:
                line = line.strip()
                if line:
                    index.add(json.loads(line))
    return index


_cache_lock = threading.Lock()
_cache: dict[str, tuple[tuple, Index]] = {}


def _manifests(concepts_dir) -> list[Path]:
    return sorted(Path(concepts_dir).glob("*/db/manifest.jsonl"))


def _signature(manifests: list[Path]) -> tuple:
    """What identifies the manifest set on disk: each file's path, mtime and size. A file that
    vanishes between the listing and the stat is simply not part of the set."""
    sig = []
    for manifest in manifests:
        try:
            stat = manifest.stat()
        except OSError:
            continue
        sig.append((str(manifest), stat.st_mtime_ns, stat.st_size))
    return tuple(sig)


def _index_for(concepts_dir) -> Index:
    """The index for `concepts_dir`, built on first use and rebuilt when a manifest changes.

    A swap, not an update: a search in flight keeps the index it started with."""
    manifests = _manifests(concepts_dir)
    key = str(Path(concepts_dir).resolve())
    signature = _signature(manifests)
    hit = _cache.get(key)
    if hit is not None and hit[0] == signature:
        return hit[1]
    with _cache_lock:                                    # single flight: one parse, however many callers
        hit = _cache.get(key)
        if hit is not None and hit[0] == signature:
            return hit[1]
        built = _build(manifests)
        _cache[key] = (signature, built)
        return built


def warm(concepts_dir) -> threading.Thread:
    """Build the index in a background thread, so the first search does not pay for the parse.

    A failure is logged and dropped here: the search that needs the index will meet the same
    error and report it to its caller, which is where it belongs."""
    def run() -> None:
        try:
            _index_for(concepts_dir)
        except Exception:
            logger.exception("could not pre-build the database-object index for %s", concepts_dir)

    thread = threading.Thread(target=run, name="dbobjects-warm", daemon=True)
    thread.start()
    return thread


def clear_cache() -> None:
    """Forget every built index. For tests and for a deliberate reload."""
    with _cache_lock:
        _cache.clear()


def _term_hits(index: Index | search_index.Entries, term: str) -> tuple[dict[int, float], set[int]]:
    """For one query term: row number -> best weight (exact word hits and fragment hits), and
    the rows where the term is an exact word of the object's name."""
    stem = _stem(term)
    best: dict[int, float] = {}
    fields = ((index.name, _W_NAME), (index.tag, _W_TAG), (index.desc, _W_DESC))

    def credit(word: str, scale: float) -> None:
        for postings, weight in fields:
            found = postings.get(word)
            if found:
                value = weight * scale
                for number in found:
                    if value > best.get(number, 0.0):
                        best[number] = value

    credit(stem, 1.0)
    exact_name = set(index.name.get(stem, ()))
    fragment = _strip(term)
    if len(fragment) >= _MIN_FRAGMENT_LEN:
        for word in index.name_vocab:
            if fragment in word:
                for number in index.raw_name[word]:
                    if _W_NAME * _FRAGMENT > best.get(number, 0.0):
                        best[number] = _W_NAME * _FRAGMENT
    return best, exact_name


def has_terms(query: str) -> bool:
    """Whether the query holds a word that can name anything."""
    return bool(_terms(query))


def rank(index: Index | search_index.Entries, query: str, keep: Callable[[tuple], bool], limit: int,
         boosts: Mapping[int, float] | None = None) -> list[tuple]:
    """The rows of `index` that answer `query`, best first, of those that `keep` accepts.

    `boosts` maps a row number to a score added after the word score is scaled, for a caller that
    knows a reason the query reaches that row which words do not carry. A boosted row is returned
    even when no word of the query matches it."""
    terms = sorted(set(_terms(query)))
    boosts = boosts or {}
    total = len(index)
    if not (terms or boosts) or not total:
        return []

    scores: dict[int, float] = {}
    matched: dict[int, int] = {}
    in_name: dict[int, int] = {}
    for term in terms:
        hits, exact_name = _term_hits(index, term)
        if not hits:
            continue
        stem = _stem(term)
        df = index.doc_freq.get(stem, 0) or max(1, min(len(hits), total))
        idf = math.log((1 + total) / (1 + df)) + 1.0
        for number, weight in hits.items():
            scores[number] = scores.get(number, 0.0) + idf * weight
            matched[number] = matched.get(number, 0) + 1
        for number in exact_name:
            in_name[number] = in_name.get(number, 0) + 1

    ranked = []
    found = scores.keys() | boosts.keys()
    heads = index.heads(found)
    for number in found:
        row = heads[number]
        if not keep(row):
            continue
        coverage = matched.get(number, 0) / max(1, len(terms))
        precision = min(1.0, in_name.get(number, 0) / max(1, index.name_len[number]))
        score = scores.get(number, 0.0) * (0.5 + 0.5 * coverage) * (_PRECISION_FLOOR + (1 - _PRECISION_FLOOR) * precision)
        ranked.append((-(score + boosts.get(number, 0.0)), row[0] or "", number))
    ranked.sort()
    return index.full([number for _, _, number in ranked[:limit]])


def search(concepts_dir, query: str, kind: str | None = None, module: str | None = None,
           limit: int = 20, *,
           prebuilt: search_index.SearchIndex | None = None) -> list[dict]:
    if not has_terms(query):
        return []

    def keep(row: tuple) -> bool:
        return (kind is None or row[1] == kind) and (module is None or row[2] == module)

    rows = None
    if prebuilt is not None:
        rows = prebuilt.db_objects(concepts_dir,
                                   lambda entries: rank(entries, query, keep, limit))
    if rows is None:
        rows = rank(_index_for(concepts_dir), query, keep, limit)
    return [
        {"id": r[0], "kind": r[1], "module": r[2], "product": r[3], "title": r[4], "description": r[5]}
        for r in rows
    ]
