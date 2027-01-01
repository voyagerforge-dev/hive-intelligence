"""`find_records` and `get_record`: the corpus records, searched and read on demand.

Records hold source files whole: documents with their sections and table rows, mapping and table
records, and diagrams. They are the same family as the database objects: generated, kept out of
the concept index, and reached only through their own two tools. `hive.gen.records` reads them from
disk, and decides which records a client context sees.

`find` searches a manifest of the elements of the newest version of each record, with the scorer
of `find_db_objects` plus a boost for an exact technical identifier of the query that an element
holds, looked up in a `hive.gen.exact_index.ExactIdentifierIndex`. Table rows are indexed whole,
every cell in full, for tables up to `BULK_TABLE_ROWS` rows; only the wire
preview is cut. A table record above `BULK_TABLE_ROWS` rows is indexed and served by its
`record.yaml` summary only (sheet names, headers, row count, and source files) without reading
`rows.jsonl`. `find` can be scoped to the records one concept card cites (`card_id`). `get`
returns one element of one version by its id. No embeddings, no network and no model call.

The manifest index is built in memory, once for each context, with filesystem stat checks
debounced by `DEFAULT_STAT_TTL_SECONDS` and immediate invalidation via `clear_cache()`.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, NamedTuple

import yaml

from hive.core.corpus import BULK_TABLE_ROWS
from hive.gen.exact_index import (
    ExactIdentifierIndex,
    extract_exact_identifiers,
    extract_table_row_identifiers,
    normalize_identifier,
)
from hive.gen.records import (
    DIAGRAM,
    DOC,
    FRONT_MATTER,
    KINDS,
    TABLE,
    Element,
    Library,
    Location,
    RecordError,
    Root,
    Unresolved,
    Version,
    locations,
    newest,
    parse_id,
    record_roots,
)
from hive.serve import dbobjects
from hive.serve.resolver import (
    card_path,
    cited_record_ids,
    client_of_id,
    clients_base,
    parse_frontmatter,
)

if TYPE_CHECKING:
    from hive.serve import search_index

logger = logging.getLogger(__name__)

MAX_LIMIT = 100
DEFAULT_AUTO_INLINE_MAX_BYTES = 16 * 1024
DEFAULT_STAT_TTL_SECONDS = 5.0
RecordMode = Literal["auto", "outline", "full"]
TableFormat = Literal["markdown", "json"]
_VALID_MODES = ("auto", "outline", "full")
_VALID_TABLE_FORMATS = ("markdown", "json")
_PREVIEW = 300
_CELL = 200

# What an exact identifier of the query adds to an element that holds it, times its idf: a
# technical name the question restates outranks any prose overlap.
_W_EXACT = 8.0

_DELETED = re.compile(r"\{--.*?--\}", re.DOTALL)
_INSERTED = re.compile(r"\{\+\+(.*?)\+\+\}", re.DOTALL)
# A cell that is one technical name, such as `WID_GEAR` or `StoreGearBatch`.
_IDENTIFIER = re.compile(r"\w+_\w+|[a-z]+[A-Z]\w*|(?:[A-Z][a-z0-9]+){2,}")
# The lines of a section that are entries of their own: its tables and figures.
_APART = re.compile(r"\||Table t\d+ \{#|\[\[figure |Caption: |Text in the picture: |Diagram: ")


def _accepted(text: object) -> str:
    """A text as it reads with every tracked change accepted: deleted text is not in it."""
    return _INSERTED.sub(r"\1", _DELETED.sub("", str(text)))


def _pending(value: object) -> bool:
    """Whether a value holds a tracked change that nobody accepted or rejected yet."""
    text = json.dumps(value, ensure_ascii=False, default=str)
    return "{++" in text or "{--" in text


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else f"{text[:limit]}..."


# -- the manifest: a ranked index of the elements, and an exact-identifier index of them ------

def _entry(version: Version, element: Element, section: str, title: str, preview: object,
           names: list[str], tags: list[str], text: list[str], pending: bool,
           identifiers: frozenset[str] | None = None
           ) -> tuple[tuple, list[str], str, str, frozenset[str]]:
    cite = version.cite if element.anchor is None else f"{version.cite}#{element.anchor}"
    row = (cite, element.type, version.kind, version.record, version.version, version.client,
           section, title, preview, pending)
    record_name = version.record.replace("/", " ")
    if identifiers is None:
        identifiers = extract_exact_identifiers("\n".join(part for part in (*names, *text) if part))
    return row, names, " ".join([record_name, section, *tags]), " ".join(text), identifiers


def _cells(fields: dict) -> dict[str, str]:
    """The cells of a row that still hold text, as they read with every change accepted."""
    shown = {str(k): _collapse_cell(_accepted("" if v is None else v)) for k, v in fields.items()}
    return {k: v for k, v in shown.items() if v}


def _row_entry(version: Version, element: Element, section: str, key: str, tags: list[str],
               extra: list[str]) -> tuple | None:
    fields = element.data.get("fields") or {}
    cells = _cells(fields)
    if not cells:
        return None
    values = list(cells.values())
    leading = [key] if key else values[:2]
    names = leading + [v for v in values if _IDENTIFIER.fullmatch(v) and v not in leading]
    return _entry(version, element, section, _cut(" - ".join(leading), _CELL),
                  {k: _cut(v, _CELL) for k, v in cells.items()},
                  names, [*tags, *cells], [*values, *extra], _pending(fields),
                  extract_table_row_identifiers([{"fields": fields}])
                  | extract_exact_identifiers("\n".join(extra)))


def _document_entries(version: Version) -> Iterator[tuple]:
    for section in version.elements("section"):
        anchor = str(section.anchor)
        title = _accepted(section.data.get("title") or "") or "front matter"
        text = version.section_text(anchor, subsections=False)
        lines = text.split("\n")[0 if anchor == FRONT_MATTER else 1:]
        body = " ".join(_accepted("\n".join(
            line for line in lines if not _APART.match(line))).split())
        yield _entry(version, section, title, title, _cut(body, _PREVIEW), [title], [], [body],
                     _pending(text))
    for row in version.elements("row"):
        heading = version.section_title(row.data.get("section"))
        found = _row_entry(version, row, heading, "", [], [])
        if found:
            yield found
    for figure in version.elements("figure"):
        caption = _accepted(figure.data.get("caption") or "")
        labels = [_accepted(t) for t in figure.data.get("text") or ()]
        if not (caption or labels):
            continue
        heading = version.section_title(figure.data.get("section"))
        yield _entry(version, figure, heading, caption or "figure",
                     _cut("; ".join(labels), _PREVIEW), [caption], ["figure"], labels,
                     _pending(figure.data))


def _table_row_count(version: Version) -> int:
    """Total row count declared in `record.yaml`, without reading `rows.jsonl`."""
    counts = version.header.get("counts")
    header_rows = counts.get("rows") if isinstance(counts, dict) else None
    sheet_total = 0
    for sheet in version.listed("sheets"):
        raw = sheet.get("rows")
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            sheet_total += raw
    if isinstance(header_rows, int) and not isinstance(header_rows, bool) and header_rows >= 0:
        return max(header_rows, sheet_total)
    return sheet_total


def _is_bulk_table(version: Version) -> bool:
    """Whether a table record exceeds `BULK_TABLE_ROWS` and must stay summary-only."""
    return version.kind == TABLE and _table_row_count(version) > BULK_TABLE_ROWS


def header_names(headers: object) -> list[str]:
    """Extract unique column header labels from a sheet's `record.yaml` headers list."""
    names: list[str] = []
    seen: set[str] = set()
    if not isinstance(headers, list):
        return names
    for item in headers:
        if isinstance(item, str):
            candidates: Sequence[object] = (item,)
        elif isinstance(item, dict):
            cols = item.get("columns")
            if isinstance(cols, dict):
                candidates = list(cols.values())
            elif isinstance(cols, list):
                candidates = cols
            else:
                candidates = ()
        else:
            candidates = ()
        for raw in candidates:
            text = " ".join(_accepted(raw).split())
            if text and text not in seen:
                seen.add(text)
                names.append(text)
    return names


def _bulk_table_entries(version: Version) -> Iterator[tuple]:
    """Summary-only search entry for a table record above `BULK_TABLE_ROWS`.

    Indexes only `record.yaml` metadata (sheet names, headers, row count, and source files)
    without opening or reading `rows.jsonl`.
    """
    row_count = _table_row_count(version)
    sheets = version.listed("sheets")
    source_files = [str(f) for f in (version.header.get("source") or {}).get("files") or () if f]
    name = version.location.name.replace("-", " ")

    sheet_names: list[str] = []
    all_headers: list[str] = []
    seen_headers: set[str] = set()
    preview_sheets: list[dict[str, Any]] = []
    for sheet in sheets:
        sheet_name = " ".join(_accepted(sheet.get("name") or sheet.get("id") or "").split())
        if sheet_name:
            sheet_names.append(sheet_name)
        headers = header_names(sheet.get("headers"))
        for header in headers:
            if header not in seen_headers:
                seen_headers.add(header)
                all_headers.append(header)
        preview_sheets.append({
            "name": _cut(sheet_name, _CELL),
            "rows": sheet.get("rows"),
            "headers": [_cut(h, _CELL) for h in headers[:50]],
        })

    names = [name, *sheet_names, *all_headers, *source_files]
    tags = ["table", "summary", *sheet_names, *all_headers]
    text = [*sheet_names, *all_headers, f"{row_count} rows", *source_files]
    preview = {
        "summary_only": True,
        "row_count": row_count,
        "sheets": preview_sheets[:20],
        "source_files": source_files[:20],
    }
    yield _entry(version, version.element(None), "", _cut(name, _CELL), preview,
                 names, tags, text, False)


def _version_entries(version: Version) -> Iterator[tuple]:
    if version.kind == DOC:
        return _document_entries(version)
    if version.kind == DIAGRAM:
        return _diagram_entries(version)
    if _is_bulk_table(version):
        return _bulk_table_entries(version)
    return _sheet_entries(version)


def _sheet_entries(version: Version) -> Iterator[tuple]:
    for row in version.elements("sheet row"):
        if row.data.get("kind") == "header":
            continue
        sheet = str(row.data.get("sheet", ""))
        group = _accepted(row.data.get("section") or "")
        comments = [_accepted(c.get("text", "")) for c in row.data.get("comments") or ()]
        found = _row_entry(version, row, sheet, _accepted(row.data.get("field") or ""), [group],
                           comments)
        if found:
            yield found


def _diagram_entries(version: Version) -> Iterator[tuple]:
    found: list[tuple[Element, str, list[str]]] = []
    for kind in ("node", "edge", "label", "diagram row"):
        for element in version.elements(kind):
            data = element.data
            if (data.get("review") or {}).get("state") == "rejected":
                continue
            detail = [str(t) for t in data.get("detail") or ()]
            if kind == "edge":
                joined = f"{data['from_label']} -> {data['to_label']}"
                label = str(data.get("label", ""))
                title = f"{joined}: {label}" if label else joined
                found.append((element, title, [label, joined, *detail]))
            elif kind == "diagram row":
                cells = [str(c) for c in data.get("cells") or ()]
                found.append((element, " | ".join(cells), cells))
            else:
                title = str(data.get("label" if kind == "node" else "text", ""))
                found.append((element, title, [title, *detail]))
    name = version.location.name.replace("-", " ")
    everything = [text for _, _, texts in found for text in texts]
    yield _entry(version, version.element(None), "", name, _cut("; ".join(everything), _PREVIEW),
                 [name], ["diagram"], everything, False)
    for element, title, texts in found:
        if title.strip():
            yield _entry(version, element, "", _cut(title, _CELL),
                         _cut("; ".join(texts[1:]), _PREVIEW), [texts[0]], ["diagram"], texts,
                         False)


class _Manifest(NamedTuple):
    ranked: dbobjects.Index
    exact: ExactIdentifierIndex       # element number -> identifiers of the element


def _build(roots: list[Root]) -> _Manifest:
    versions: dict[tuple[str, str], list[Version]] = {}
    for root in roots:
        for location in locations(root):
            version = Version(location)
            versions.setdefault((version.kind, version.record), []).append(version)
    index = dbobjects.Index()
    exact = ExactIdentifierIndex()
    for _, held in sorted(versions.items()):
        for version in newest(held):
            for row, names, tags, text, identifiers in _version_entries(version):
                exact.add(str(len(index.rows)), identifiers)
                index.add_entry(row, names, tags, text, identifiers_in_description=True)
    return _Manifest(index, exact)


_cache_lock = threading.Lock()
# key -> (checked_monotonic_ts, signature, built)
_cache: dict[tuple, tuple[float, tuple, _Manifest | _Failed]] = {}

_cited_cache_lock = threading.Lock()
# (roots_key, record_id) -> (checked_monotonic_ts, signature, identifiers | _Failed)
_cited_exact_cache: dict[tuple, tuple[float, tuple, frozenset[str] | _Failed]] = {}


def _signature_for_locations(locs: Sequence[Location]) -> tuple:
    """What identifies a set of record locations on disk: each file's path, mtime and size."""
    found = []
    for location in locs:
        for file in location.files():
            try:
                stat = file.stat()
            except OSError:
                continue
            found.append((str(file), stat.st_mtime_ns, stat.st_size))
    return tuple(found)


def _signature(roots: list[Root]) -> tuple:
    """What identifies the record files on disk: each file's path, mtime and size."""
    return _signature_for_locations(
        [location for root in roots for location in locations(root)]
    )


class _Failed(NamedTuple):
    message: str


def _cached(cache: dict, roots: list[Root], build: Callable[[list[Root]], Any]) -> Any:
    """What `build` makes of `roots`, rebuilt when a record file changes.

    The files are stat-ed at most once in `DEFAULT_STAT_TTL_SECONDS`, so a warm call does not walk
    the disk; `clear_cache()` drops everything at once. A record that cannot be read fails the
    build with a `RecordError`. When the content of a file caused it, that failure is kept like a
    result and raised again, as a new error, until a record file changes: a broken record costs one
    parse and not one for each call. A file that the operating system refused to read is not kept,
    because a change of permissions does not change the signature; it is tried again on each call."""
    key = tuple((str(root.path), root.client) for root in roots)
    now = time.monotonic()
    with _cache_lock:                       # single flight: one parse, however many callers
        hit = cache.get(key)
        if hit is not None and (now - hit[0]) < DEFAULT_STAT_TTL_SECONDS:
            built = hit[2]
        else:
            signature = _signature(roots)
            if hit is not None and hit[1] == signature:
                built = hit[2]
            else:
                try:
                    built = build(roots)
                except RecordError as error:
                    if isinstance(error.__cause__, OSError):
                        raise
                    built = _Failed(str(error))
            cache[key] = (now, signature, built)
    if isinstance(built, _Failed):
        raise RecordError(built.message) from None
    return built


def _index_for(roots: list[Root]) -> _Manifest:
    """The manifest of one context."""
    return _cached(_cache, roots, _build)


def warm_shared(records_dir: object) -> None:
    """Build the shared (non-client) record manifest into the process cache.

    Client-scoped record manifests are deliberately excluded so warming does not hold
    client record memory for the life of the server.
    """
    roots = record_roots(records_dir, "", client=None)
    if roots:
        _index_for(roots)


def _parse_record_ref(record_id: str) -> tuple[str, str] | None:
    """Split a versionless record id (`<ns>/<kind>/<name>`) into `(kind, name)`."""
    parsed = parse_id(f"{record_id}@_")
    if parsed is None or parsed.record != record_id:
        return None
    return parsed.kind, parsed.name


def _build_cited_record_exact_ids(
    locs: Sequence[Location],
    record_id: str,
) -> frozenset[str]:
    """Extract exact identifiers from the newest version(s) of one cited record."""
    matching = [version for loc in locs if (version := Version(loc)).record == record_id]
    if not matching:
        return frozenset()
    identifiers: set[str] = set()
    for version in newest(matching):
        for _, _, _, _, entry_ids in _version_entries(version):
            identifiers.update(tok for raw in entry_ids if (tok := normalize_identifier(raw)))
    return frozenset(identifiers)


def _cited_record_exact_ids(roots: list[Root], record_id: str) -> frozenset[str]:
    """Cached exact identifiers for one cited record, resolving only its locations on disk."""
    parsed = _parse_record_ref(record_id)
    if parsed is None:
        return frozenset()
    kind, name = parsed
    key = (tuple((str(root.path), root.client) for root in roots), record_id)
    now = time.monotonic()
    with _cited_cache_lock:
        hit = _cited_exact_cache.get(key)
    if hit is not None and (now - hit[0]) < DEFAULT_STAT_TTL_SECONDS:
        built = hit[2]
    else:
        locs = [loc for root in roots for loc in locations(root, kind=kind, name=name)]
        signature = _signature_for_locations(locs)
        if hit is not None and hit[1] == signature:
            built = hit[2]
        else:
            try:
                built = _build_cited_record_exact_ids(locs, record_id)
            except RecordError as error:
                if isinstance(error.__cause__, OSError):
                    raise
                built = _Failed(str(error))
        with _cited_cache_lock:
            _cited_exact_cache[key] = (now, signature, built)
    if isinstance(built, _Failed):
        raise RecordError(built.message) from None
    return built


class _CitedIdentifiers:
    """Lookup view over the cached normalized identifiers of a few cited records.

    Holds the per-record frozensets themselves, so building one copies nothing; a lookup scans
    only the cited records for one token."""

    def __init__(self, by_record: dict[str, frozenset[str]]) -> None:
        self._by_record = by_record

    def lookup(self, identifier: str) -> frozenset[str]:
        tok = normalize_identifier(identifier)
        if not tok:
            return frozenset()
        return frozenset(rid for rid, ids in self._by_record.items() if tok in ids)


def _cited_exact_index(
    roots: list[Root],
    record_ids: set[str],
    *,
    asked: frozenset[str],
    prebuilt: search_index.SearchIndex | None = None,
) -> _CitedIdentifiers | None:
    """A lookup view covering only `record_ids` under `roots`, asked about `asked` alone."""
    if not roots or not record_ids:
        return None
    if prebuilt is not None:
        held = prebuilt.cited_identifiers(roots, record_ids, asked)
        if held is not None:
            return _CitedIdentifiers(held)
    by_record: dict[str, frozenset[str]] = {}
    for record_id in sorted(record_ids):
        try:
            identifiers = _cited_record_exact_ids(roots, record_id)
        except (RecordError, OSError) as error:
            logger.warning("skipping cited-record exact identifiers for %s: %s", record_id, error)
            continue
        if identifiers:
            by_record[record_id] = identifiers
    return _CitedIdentifiers(by_record)


def propagate_record_exact_ids(
    cards: list[dict],
    records_dir: object = None,
    clients_dir: object = None,
    *,
    client: str | None = None,
    asked: frozenset[str],
    prebuilt: search_index.SearchIndex | None = None,
) -> list[dict]:
    """Give each scoped candidate card that cites records (`_cited_records`) the cached
    exact-identifier indexes that own those records' identifiers (`_record_indexes`). `asked`
    holds the identifiers of the query, and the indexes are looked up with no other.

    Indexes only the specific records cited by `cards`, without scanning uncited records or
    every table record in the tree.

    Strictly enforces client isolation via `client_of_id`:
    - Shared cards (`client_of_id(id) is None`) ONLY see the index of shared records under
      `records_dir`, NEVER any client record under `clients_dir`.
    - Client cards (`client_of_id(id) == client`) see the shared index plus the index of that
      exact client's records under `clients_dir/<client>/`.

    A citation names a record, and a record's identifiers are those of its newest version, so a
    versioned citation (`spec@v1`) propagates what `find_records` can find (`spec`'s newest).
    """
    has_records = bool(records_dir and str(records_dir).strip())
    has_client = bool(client is not None and clients_dir and str(clients_dir).strip())
    if not cards or (not has_records and not has_client):
        return cards

    shared_cited: set[str] = set()
    client_cited: set[str] = set()
    for card in cards:
        cited = card.get("_cited_records")
        if not cited:
            continue
        card_client = client_of_id(str(card.get("id") or ""))
        if card_client is not None and card_client != client:
            continue
        if has_records:
            shared_cited.update(cited)
        if has_client and card_client is not None:
            client_cited.update(cited)
    if not shared_cited and not client_cited:
        return cards

    try:
        shared_roots = record_roots(records_dir, "", client=None) if shared_cited else []
        client_only_roots = (
            [r for r in record_roots("", clients_dir, client=client) if r.client == client]
            if client_cited
            else []
        )
    except OSError as error:
        logger.warning("skipping cited-record exact identifiers: %s", error)
        return cards

    shared = _cited_exact_index(shared_roots, shared_cited, asked=asked, prebuilt=prebuilt)
    own = _cited_exact_index(client_only_roots, client_cited, asked=asked, prebuilt=prebuilt)
    if shared is None and own is None:
        return cards

    enriched: list[dict] = []
    for card in cards:
        cited = card.get("_cited_records")
        card_client = client_of_id(str(card.get("id") or ""))
        if not cited or (card_client is not None and card_client != client):
            enriched.append(card)
            continue
        indexes = tuple(i for i in (shared, own if card_client is not None else None)
                        if i is not None)
        if not indexes:
            enriched.append(card)
            continue
        updated = dict(card)
        updated["_record_indexes"] = indexes
        enriched.append(updated)
    return enriched


def clear_cache() -> None:
    """Forget every built manifest and cited-record index. For tests and deliberate reload."""
    with _cache_lock:
        _cache.clear()
    with _cited_cache_lock:
        _cited_exact_cache.clear()


def _resolve_card_scope(
    concepts_dir: object,
    clients_dir: object,
    card_id: str,
    client: str | None,
) -> tuple[str | None, frozenset[str]] | None:
    """Resolve `card_id` to `(card_client, cited_record_ids)` under strict client isolation.

    Returns `None` (fail-closed) when `card_id` is out of `client`'s scope, missing,
    traverses outside its root, or cites no source records.
    """
    cleaned = card_id.strip()
    if not cleaned:
        return None
    card_client = client_of_id(cleaned)
    if card_client is not None and card_client != client:
        return None
    path: Path | None
    if card_client is not None:
        if clients_base(clients_dir) is None:
            return None
        path = card_path(None, cleaned, clients_dir)
    else:
        if concepts_dir is None or not str(concepts_dir).strip():
            raise ValueError("CONCEPTS_DIR must name an existing directory when card_id is set")
        cpath = Path(str(concepts_dir).strip()).expanduser()
        if not cpath.is_dir():
            raise ValueError("CONCEPTS_DIR must name an existing directory when card_id is set")
        path = card_path(cpath, cleaned, clients_dir=None)

    if path is None:
        return None
    try:
        frontmatter = parse_frontmatter(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    cited_records = cited_record_ids(frontmatter)
    if not cited_records:
        return None
    return card_client, cited_records


def find(records_dir, clients_dir, query: str, client: str | None = None,
         kind: str | None = None, record: str | None = None, limit: int = 20,
         card_id: str | None = None, concepts_dir=None, *,
         prebuilt: search_index.SearchIndex | None = None) -> list[dict]:
    """The elements that answer `query`, best first, among the records that `client` sees.

    When `card_id` is provided, restricts search to source records cited in that card's
    `sources:` frontmatter, strictly enforcing client isolation (fail-closed if `card_id`
    belongs to another client, is missing, or cites no resolvable records).
    """
    if kind is not None and kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_LIMIT}")

    card_scope: tuple[str | None, frozenset[str]] | None = None
    if card_id is not None:
        card_scope = _resolve_card_scope(concepts_dir, clients_dir, card_id, client)
        if card_scope is None:
            return []

    roots = record_roots(records_dir, clients_dir, client)
    exact_query = extract_exact_identifiers(query)
    if not roots or not (exact_query or dbobjects.has_terms(query)):
        return []

    def keep(row: tuple) -> bool:
        if kind is not None and row[2] != kind:
            return False
        if record is not None and row[3] != record:
            return False
        if card_scope is not None:
            scoped_client, cited_records = card_scope
            if row[3] not in cited_records:
                return False
            # Shared cards may never match client records, even when `client` is passed.
            if scoped_client is None and row[5] is not None:
                return False
        return True

    def best(ranked: dbobjects.Index | search_index.Entries,
             exact: ExactIdentifierIndex | search_index.EntryIdentifiers) -> list[tuple]:
        boosts: dict[int, float] = {}
        for token in exact_query:
            owners = exact.lookup(token)
            if owners:
                boost = _W_EXACT * exact.idf(token)
                for owner in owners:
                    boosts[int(owner)] = boosts.get(int(owner), 0.0) + boost
        return dbobjects.rank(ranked, query, keep, limit, boosts)

    rows = None
    if prebuilt is not None:
        rows = prebuilt.records(roots, lambda entries: best(entries, entries.exact))
    if rows is None:
        manifest = _index_for(roots)
        rows = best(manifest.ranked, manifest.exact)
    hits = []
    for row in rows:
        cite, element, _, held, version, owner, section, title, preview, pending = row
        hit = {"id": cite, "type": element, "record": held, "version": version, "client": owner,
               "section": section or None, "title": title, "preview": preview}
        if pending:
            hit["pending_change"] = True
        hits.append({key: value for key, value in hit.items() if value is not None})
    return hits


def listing(records_dir, clients_dir, client: str | None = None) -> list[dict]:
    """The newest version of each record that `client` sees, by record id."""
    versions: dict[tuple[str, str], list[Version]] = {}
    for root in record_roots(records_dir, clients_dir, client):
        for location in locations(root):
            version = Version(location)
            versions.setdefault((version.kind, version.record), []).append(version)
    return [{"id": version.cite, "kind": version.kind, "name": version.location.name,
             "version": version.version, "client": version.client}
            for _, held in sorted(versions.items(), key=lambda item: item[0][1])
            for version in newest(held)]


# -- one element ------------------------------------------------------------------------------

def _paged(items: list, offset: int, max_chars: int) -> dict:
    """The items from `offset` that fit in one answer, at least one, and where the next starts."""
    page: list = []
    used = 0
    for item in items[offset:]:
        used += len(json.dumps(item, ensure_ascii=False, default=str))
        if page and used > max_chars:
            break
        page.append(item)
    reached = offset + len(page)
    found: dict = {"row_count": len(items), "rows": page}
    if reached < len(items):
        found["next_offset"] = reached
    return found


def _paged_lists(lists: dict[str, list], offset: int, max_chars: int) -> dict:
    """One page of several lists that are read one after another, with one offset for all."""
    page = _paged([(key, item) for key, items in lists.items() for item in items],
                  offset, max_chars)
    found: dict = {key: [item for held, item in page["rows"] if held == key] for key in lists}
    if "next_offset" in page:
        found["next_offset"] = page["next_offset"]
    return found


def _section(version: Version, element: Element, offset: int, max_chars: int) -> dict:
    anchor = str(element.anchor)
    data = element.data
    text = version.section_text(anchor)
    below = [{"id": f"{version.cite}#{s['id']}", "title": s.get("title")}
             for s in version.subsections(anchor)]
    if len(text) > max_chars:
        # The section alone. Each subsection is listed, to be read by its own id.
        text = version.section_text(anchor, subsections=False)
    found: dict = {"title": data.get("title"), "number": data.get("number"),
                   "level": data.get("level"), "parent": data.get("parent"),
                   "text": text[offset: offset + max_chars], "pending_change": _pending(text)}
    if below:
        found["subsections"] = below
    if offset + max_chars < len(text):
        found["next_offset"] = offset + max_chars
    return found


def _table_columns(declared: object, rows: Sequence[dict[str, Any]]) -> list[str]:
    cols: list[str] = []
    seen: set[str] = set()
    for row in rows:
        fields = row.get("fields")
        if isinstance(fields, dict):
            for key in fields:
                name = str(key)
                if name not in seen:
                    seen.add(name)
                    cols.append(name)
    if cols:
        return cols
    if isinstance(declared, list):
        return [str(c) for c in declared]
    return []


def _collapse_cell(value: object) -> str:
    return " ".join(str("" if value is None else value).split())


def _md_cell(value: object) -> str:
    return _collapse_cell(value).replace("|", "\\|")


def _row_label(row: dict[str, Any]) -> str:
    return str(row.get("id", "")).rpartition("#")[2]


def _render_table_markdown(
    declared_columns: object,
    rows: Sequence[dict[str, Any]],
    offset: int,
    max_chars: int | None,
) -> tuple[str, list[dict[str, Any]], int | None]:
    """Render rows of a table as a Markdown pipe table (any count of columns but two, with the
    row id first) or `[row id] key: value` bullets (two columns)."""
    cols = _table_columns(declared_columns, rows)
    if not rows or offset >= len(rows):
        if len(cols) == 2 or not cols:
            return "", [], None
        header = "| row | " + " | ".join(_md_cell(c) for c in cols) + " |"
        sep = "|" + "|".join("---" for _ in range(len(cols) + 1)) + "|"
        return f"{header}\n{sep}", [], None

    page_rows: list[dict[str, Any]] = []
    if len(cols) == 2:
        k_col, v_col = cols[0], cols[1]
        lines: list[str] = []
        used = 0
        for row in rows[offset:]:
            fields = row.get("fields") or {}
            key = _collapse_cell(fields.get(k_col, ""))
            val = _collapse_cell(fields.get(v_col, ""))
            if key and val:
                line = f"- [{_row_label(row)}] {key}: {val}"
            elif key:
                line = f"- [{_row_label(row)}] {key}"
            else:
                line = f"- [{_row_label(row)}] {val}"
            added = len(line) + (1 if lines else 0)
            if page_rows and max_chars is not None and used + added > max_chars:
                break
            lines.append(line)
            page_rows.append(row)
            used += added
        reached = offset + len(page_rows)
        next_offset = reached if reached < len(rows) else None
        return "\n".join(lines), page_rows, next_offset

    header = "| row | " + " | ".join(_md_cell(c) for c in cols) + " |"
    sep = "|" + "|".join("---" for _ in range(len(cols) + 1)) + "|"
    lines = [header, sep]
    used = len(header) + 1 + len(sep)
    for row in rows[offset:]:
        fields = row.get("fields") or {}
        cells = [_md_cell(_row_label(row)), *(_md_cell(fields.get(c, "")) for c in cols)]
        line = "| " + " | ".join(cells) + " |"
        added = 1 + len(line)
        if page_rows and max_chars is not None and used + added > max_chars:
            break
        lines.append(line)
        page_rows.append(row)
        used += added
    reached = offset + len(page_rows)
    next_offset = reached if reached < len(rows) else None
    return "\n".join(lines), page_rows, next_offset


def _whole(
    version: Version,
    offset: int,
    max_chars: int,
    *,
    mode: RecordMode = "auto",
) -> dict:
    """The outline or full text of a document, outline of a spreadsheet, or diagram whole."""
    header = version.header

    def listed(key: str, *fields: str) -> list[dict]:
        return [{"id": item.get("cite") or f"{version.cite}#{item['id']}",
                 **{f: item.get(f) for f in fields}} for item in version.listed(key)]

    if version.kind == DOC:
        body = version.body_text
        text_bytes = len(body.encode("utf-8"))
        if mode == "full":
            found: dict[str, Any] = {
                "text": body[offset: offset + max_chars],
                "text_bytes": text_bytes,
                "pending_change": _pending(body),
            }
            if offset + max_chars < len(body):
                found["next_offset"] = offset + max_chars
            return found

        outline = _paged_lists(
            {"sections": listed("sections", "number", "title", "level"),
             "tables": listed("tables", "section", "rows", "columns", "caption"),
             "figures": listed("figures", "section", "state", "caption")},
            offset, max_chars,
        )
        if mode == "outline":
            return {**outline, "text_bytes": text_bytes}

        # mode == "auto": inline full clean body when within the byte threshold and page budget.
        if offset == 0 and text_bytes <= DEFAULT_AUTO_INLINE_MAX_BYTES and len(body) <= max_chars:
            return {
                **outline,
                "text": body,
                "text_bytes": text_bytes,
                "inline_full": True,
                "pending_change": _pending(body),
            }
        return {
            **outline,
            "text_bytes": text_bytes,
            "inline_full": False,
            "hint": (
                f"Document body is {text_bytes} bytes (auto-inline threshold is "
                f"{DEFAULT_AUTO_INLINE_MAX_BYTES} bytes). Pass mode='full' to read paged full text "
                f"(up to {max_chars} chars per page) or sections=[...] to fetch specific "
                f"sections/tables in one call."
            ),
        }
    if version.kind == DIAGRAM:
        paged = _paged_lists(
            {"nodes": version.listed("nodes"),
             "edges": [e.data for e in version.elements("edge")],
             "labels": version.listed("labels"), "table_rows": version.listed("rows"),
             "mermaid": str(header.get("mermaid") or "").splitlines(keepends=True)},
            offset, max_chars)
        return {"derivation": header.get("derivation"), "review": header.get("review"),
                **paged, "mermaid": "".join(paged["mermaid"])}
    if _is_bulk_table(version):
        row_count = _table_row_count(version)
        return {
            "summary_only": True,
            "row_count": row_count,
            "counts": header.get("counts"),
            **_paged_lists(
                {"sheets": listed("sheets", "name", "state", "rows", "headers"),
                 "notes": version.listed("notes")},
                offset,
                max_chars,
            ),
            "hint": (
                f"Table record has {row_count} rows, above the {BULK_TABLE_ROWS:,}-row "
                "cap; returning record.yaml summary only without loading rows.jsonl."
            ),
        }
    return {"counts": header.get("counts"),
            **_paged_lists({"sheets": listed("sheets", "name", "state", "rows", "headers"),
                            "notes": version.listed("notes")}, offset, max_chars)}


def _table_content(
    version: Version,
    element: Element,
    offset: int,
    max_chars: int,
    *,
    table_format: TableFormat = "markdown",
) -> dict:
    data = element.data
    rows = [{"id": r["id"], "fields": r.get("fields")}
            for r in version.rows_of_table(str(data["id"]))]
    if table_format == "json":
        return {"columns": data.get("columns"), "caption": data.get("caption"),
                "table_format": "json",
                **_paged(rows, offset, max_chars), "pending_change": _pending(rows)}
    rendered, page_rows, next_offset = _render_table_markdown(
        data.get("columns"), rows, offset, max_chars
    )
    found: dict[str, Any] = {
        "columns": data.get("columns"),
        "caption": data.get("caption"),
        "table_format": "markdown",
        "row_count": len(rows),
        "text": rendered,
        "pending_change": _pending(page_rows),
    }
    if next_offset is not None:
        found["next_offset"] = next_offset
    return found


def _section_without_requested(version: Version, anchor: str, requested: set[str]) -> str:
    """A section with every section under it, except those requested on their own and what is
    under them: those get their own block."""
    left_out: set[str] = set()
    ids = [anchor]
    for below in version.subsections(anchor):
        below_id = str(below["id"])
        if below_id in requested or below.get("parent") in left_out:
            left_out.add(below_id)
        else:
            ids.append(below_id)
    parts = (version.section_text(a, subsections=False) for a in ids)
    return "\n\n".join(part for part in parts if part)


def _format_multi_element(
    version: Version,
    anchor: str,
    element: Element,
    *,
    requested_set: set[str],
    table_format: TableFormat,
) -> str:
    data = element.data
    if element.type == "section":
        title = str(data.get("title") or "").strip()
        label = f" ({title})" if title else ""
        body = _section_without_requested(version, anchor, requested_set)
        return f"=== {version.cite}#{anchor}{label} ===\n{body}"
    caption = str(data.get("caption") or "").strip()
    label = f"Table: {caption}" if caption else "Table"
    rows = [{"id": r["id"], "fields": r.get("fields")}
            for r in version.rows_of_table(str(data["id"]))]
    if table_format == "markdown":
        rendered, _, _ = _render_table_markdown(data.get("columns"), rows, 0, None)
        columns = _table_columns(data.get("columns"), rows)
        if len(columns) == 2:
            rendered = f"Columns: {', '.join(columns)}\n{rendered}"
    else:
        rendered = json.dumps(rows, ensure_ascii=False)
    return f"=== {version.cite}#{anchor} ({label}) ===\n{rendered}"


def _multi_sections(
    version: Version,
    sections: Sequence[str],
    max_chars: int,
    *,
    table_format: TableFormat,
) -> dict[str, Any]:
    wanted_anchors = list(dict.fromkeys(item.strip() for item in sections))

    resolved: list[tuple[str, Element]] = []
    unknown: list[str] = []
    unsupported: list[str] = []
    for anchor in wanted_anchors:
        try:
            element = version.element(anchor)
        except Unresolved:
            unknown.append(anchor)
            continue
        if element.type in ("section", "table"):
            resolved.append((anchor, element))
        else:
            unsupported.append(anchor)

    if not resolved:
        reasons = []
        if unknown:
            reasons.append(f"unknown section/table id(s) in {version.cite}: {', '.join(unknown)}")
        if unsupported:
            reasons.append(f"not a section or table: {', '.join(unsupported)}")
        found: dict[str, Any] = {"found": False, "reason": "; ".join(reasons)}
        if unknown:
            found["unknown_sections"] = unknown
        if unsupported:
            found["unsupported_sections"] = unsupported
        return found

    requested_set = {anchor for anchor, _ in resolved}
    parts: list[str] = []
    returned: list[str] = []
    truncated: list[str] = []
    has_table = False
    used = 0

    for idx, (anchor, element) in enumerate(resolved):
        if element.type == "table":
            has_table = True
        block = _format_multi_element(
            version, anchor, element, requested_set=requested_set, table_format=table_format
        )
        sep = 2 if parts else 0
        if used + sep + len(block) <= max_chars:
            parts.append(block)
            returned.append(anchor)
            used += sep + len(block)
        elif not parts and max_chars > 0:
            parts.append(block[:max_chars])
            returned.append(anchor)
            truncated.extend(a for a, _ in resolved[idx:])
            break
        else:
            truncated.extend(a for a, _ in resolved[idx:])
            break

    text = "\n\n".join(parts)
    result: dict[str, Any] = {
        "text": text,
        "sections_returned": returned,
        "pending_change": _pending(text),
    }
    if has_table:
        result["table_format"] = table_format
    if truncated:
        result["truncated_sections"] = truncated
    if unknown:
        result["unknown_sections"] = unknown
    if unsupported:
        result["unsupported_sections"] = unsupported
    return result


def _content(
    version: Version,
    element: Element,
    offset: int,
    max_chars: int,
    *,
    mode: RecordMode = "auto",
    table_format: TableFormat = "markdown",
) -> dict:
    data = element.data
    match element.type:
        case "record":
            return _whole(
                version,
                offset,
                max_chars,
                mode=mode,
            )
        case "section":
            return _section(version, element, offset, max_chars)
        case "table":
            return _table_content(version, element, offset, max_chars, table_format=table_format)
        case "sheet":
            if _is_bulk_table(version):
                row_count = _table_row_count(version)
                sheet_rows = data.get("rows")
                return {
                    "name": data.get("name"),
                    "state": data.get("state"),
                    "headers": data.get("headers"),
                    "row_count": (
                        sheet_rows
                        if isinstance(sheet_rows, int) and not isinstance(sheet_rows, bool)
                        else row_count
                    ),
                    "summary_only": True,
                    "hint": (
                        f"Table record has {row_count} rows, above the "
                        f"{BULK_TABLE_ROWS:,}-row cap; returning sheet summary from "
                        "record.yaml without loading rows.jsonl."
                    ),
                }
            rows = [{k: v for k, v in r.items() if k != "sheet"}
                    for r in version.rows_of_sheet(str(element.anchor))]
            return {"name": data.get("name"), "state": data.get("state"),
                    "headers": data.get("headers"), **_paged(rows, offset, max_chars)}
        case "column row":
            return {"columns": data.get("columns")}
        case "row":
            return {"table": data.get("table"), "row": data.get("row"),
                    "fields": data.get("fields"),
                    "pending_change": _pending(data.get("fields"))}
        case _:
            held = {k: v for k, v in data.items() if k not in ("id", "cite", "section")}
            if element.type == "sheet row" and data.get("section"):
                held["group"] = data["section"]
            return {**held, "pending_change": _pending(held)}


def _bulk_table_element(version: Version, anchor: str | None) -> Element | None:
    """Resolve a summary-level element of a bulk table using only `record.yaml`."""
    if anchor is None:
        return Element("record", None, version.header)
    sheet = next((s for s in version.listed("sheets") if str(s["id"]) == anchor), None)
    if sheet is not None:
        return Element("sheet", anchor, sheet)
    wanted = f"{version.cite}#{anchor}"
    note = next((n for n in version.listed("notes") if n["id"] == wanted), None)
    if note is not None:
        return Element("note", anchor, note)
    return None


def get(
    records_dir,
    clients_dir,
    record_id: str,
    client: str | None = None,
    offset: int = 0,
    max_chars: int = 40_000,
    *,
    mode: RecordMode = "auto",
    sections: list[str] | None = None,
    table_format: TableFormat = "markdown",
) -> dict:
    """One element, multiple elements, or one version of a record, by id, as `client` sees it.

    An id that resolves to nothing is an answer, `found: false` with the reason, and not an
    error. A client record that the context does not see is answered as one that is not there.
    """
    if offset < 0:
        raise ValueError("offset must not be negative")
    if mode not in _VALID_MODES:
        raise ValueError(f"mode must be one of {', '.join(_VALID_MODES)}")
    if table_format not in _VALID_TABLE_FORMATS:
        raise ValueError(f"table_format must be one of {', '.join(_VALID_TABLE_FORMATS)}")
    if sections is not None and (
        not isinstance(sections, list)
        or not sections
        or not all(isinstance(item, str) and item.strip() for item in sections)
    ):
        raise ValueError("sections must be a non-empty list of section or table ids")
    wanted = parse_id(record_id.strip())
    if wanted is None:
        return {"id": record_id, "found": False,
                "reason": "not a record id: use <namespace>/<doc|mapping|table|diagram>/<name>"
                          "@<version>, with #<element> for one element"}
    if sections is not None and wanted.anchor is not None:
        raise ValueError(
            "sections cannot be combined with a #element anchor in record_id; "
            "pass the whole record id without #element"
        )
    library = Library(record_roots(records_dir, clients_dir, client))
    try:
        version = library.find(wanted)
    except Unresolved as error:
        return {"id": record_id, "found": False, "reason": str(error)}
    if _is_bulk_table(version):
        element = _bulk_table_element(version, wanted.anchor)
        if element is None:
            row_count = _table_row_count(version)
            return {
                "id": record_id,
                "found": False,
                "summary_only": True,
                "row_count": row_count,
                "reason": (
                    f"table record {version.cite} has {row_count} rows, above the "
                    f"{BULK_TABLE_ROWS:,}-row cap; row-level elements are not loaded "
                    f"(fetch {version.cite} for the summary)"
                ),
            }
    else:
        try:
            element = version.element(wanted.anchor)
        except Unresolved as error:
            return {"id": record_id, "found": False, "reason": str(error)}
    versions = library.versions(wanted)
    found: dict[str, Any] = {
        "id": str(wanted), "found": True, "type": element.type, "record": version.record,
        "version": version.version, "versions": [v.version for v in versions],
        "newest_versions": [v.version for v in newest(versions)],
        "source_files": (version.header.get("source") or {}).get("files"),
    }
    if version.client is not None:
        found["client"] = version.client
    if sections is not None:
        if version.kind != DOC:
            return {
                "id": str(wanted),
                "found": False,
                "reason": f"sections is only supported for document records, not {version.kind}",
            }
        multi = _multi_sections(version, sections, max_chars, table_format=table_format)
        if multi.get("found") is False:
            return {"id": str(wanted), **multi}
        found["type"] = "sections"
        return {**found, **{k: v for k, v in multi.items() if v is not None}}
    section = element.data.get("section") if version.kind == DOC else None
    if section:
        found["section"] = {"id": section, "title": version.section_title(section)}
    content = _content(
        version,
        element,
        offset,
        max_chars,
        mode=mode,
        table_format=table_format,
    )
    return {**found, **{k: v for k, v in content.items() if v is not None}}
