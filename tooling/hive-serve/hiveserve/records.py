"""`find_records` and `get_record`: the corpus records, searched and read on demand.

Records hold source files whole: documents with their sections and table rows, mapping and table
records, and diagrams. They are the same family as the database objects: generated, kept out of
the concept index, and reached only through their own two tools. `hivegen.records` reads them from
disk, and decides which records a client context sees.

`find` searches a manifest of the elements of the newest version of each record, with the scorer
of `find_db_objects`. `get` returns one element of one version by its id. No embeddings, no network
and no model call.

The manifest is built in memory, once for each context, and rebuilt when a record file changes.
"""
from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator

from hivegen.records import (
    DIAGRAM,
    DOC,
    FRONT_MATTER,
    KINDS,
    Element,
    Library,
    Root,
    Unresolved,
    Version,
    locations,
    newest,
    parse_id,
    record_roots,
)

from hiveserve import dbobjects

MAX_LIMIT = 100
_PREVIEW = 300
_CELL = 200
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


# -- the manifest -----------------------------------------------------------------------------

def _entry(version: Version, element: Element, section: str, title: str, preview: object,
           names: list[str], tags: list[str], text: list[str], pending: bool
           ) -> tuple[tuple, list[str], str, str]:
    cite = version.cite if element.anchor is None else f"{version.cite}#{element.anchor}"
    row = (cite, element.type, version.kind, version.record, version.version, version.client,
           section, title, preview, pending)
    record_name = version.record.replace("/", " ")
    return row, names, " ".join([record_name, section, *tags]), " ".join(text)


def _cells(fields: dict) -> dict[str, str]:
    """The cells of a row that still hold text, as they read with every change accepted."""
    shown = {str(k): " ".join(_accepted(v).split()) for k, v in fields.items()}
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
                  names, [*tags, *cells], [*values, *extra], _pending(fields))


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
        section = version.section_title(row.data.get("section"))
        found = _row_entry(version, row, section, "", [], [])
        if found:
            yield found
    for figure in version.elements("figure"):
        caption = _accepted(figure.data.get("caption") or "")
        labels = [_accepted(t) for t in figure.data.get("text") or ()]
        if not (caption or labels):
            continue
        section = version.section_title(figure.data.get("section"))
        yield _entry(version, figure, section, caption or "figure",
                     _cut("; ".join(labels), _PREVIEW), [caption], ["figure"], labels,
                     _pending(figure.data))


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


def _build(roots: list[Root]) -> dbobjects.Index:
    versions: dict[tuple[str, str], list[Version]] = {}
    for root in roots:
        for location in locations(root):
            version = Version(location)
            versions.setdefault((version.kind, version.record), []).append(version)
    index = dbobjects.Index()
    for _, held in sorted(versions.items()):
        for version in newest(held):
            entries = (_document_entries(version) if version.kind == DOC
                       else _diagram_entries(version) if version.kind == DIAGRAM
                       else _sheet_entries(version))
            for row, names, tags, text in entries:
                index.add_entry(row, names, tags, text, identifiers_in_description=True)
    return index


_cache_lock = threading.Lock()
_cache: dict[tuple, tuple[tuple, dbobjects.Index]] = {}


def _signature(roots: list[Root]) -> tuple:
    """What identifies the record files on disk: each file's path, mtime and size."""
    found = []
    for root in roots:
        for location in locations(root):
            for file in location.files():
                try:
                    stat = file.stat()
                except OSError:
                    continue
                found.append((str(file), stat.st_mtime_ns, stat.st_size))
    return tuple(found)


def _index_for(roots: list[Root]) -> dbobjects.Index:
    """The manifest index of one context, rebuilt when a record file changes."""
    key = tuple((str(root.path), root.client) for root in roots)
    signature = _signature(roots)
    with _cache_lock:                       # single flight: one parse, however many callers
        hit = _cache.get(key)
        if hit is None or hit[0] != signature:
            hit = _cache[key] = (signature, _build(roots))
        return hit[1]


def clear_cache() -> None:
    """Forget every built manifest. For tests and for a deliberate reload."""
    with _cache_lock:
        _cache.clear()


def find(records_dir, clients_dir, query: str, client: str | None = None,
         kind: str | None = None, record: str | None = None, limit: int = 20) -> list[dict]:
    """The elements that answer `query`, best first, among the records that `client` sees."""
    if kind is not None and kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be 1 to {MAX_LIMIT}")
    roots = record_roots(records_dir, clients_dir, client)
    if not roots or not dbobjects.has_terms(query):
        return []

    def keep(row: tuple) -> bool:
        return (kind is None or row[2] == kind) and (record is None or row[3] == record)

    hits = []
    for row in dbobjects.rank(_index_for(roots), query, keep, limit):
        cite, element, _, held, version, owner, section, title, preview, pending = row
        hit = {"id": cite, "type": element, "record": held, "version": version, "client": owner,
               "section": section or None, "title": title, "preview": preview}
        if pending:
            hit["pending_change"] = True
        hits.append({key: value for key, value in hit.items() if value is not None})
    return hits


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


def _whole(version: Version, offset: int, max_chars: int) -> dict:
    """The outline of a document or a spreadsheet record, or a diagram record whole, in pages."""
    header = version.header

    def listed(key: str, *fields: str) -> list[dict]:
        return [{"id": item.get("cite") or f"{version.cite}#{item['id']}",
                 **{f: item.get(f) for f in fields}} for item in version.listed(key)]

    if version.kind == DOC:
        return _paged_lists(
            {"sections": listed("sections", "number", "title", "level"),
             "tables": listed("tables", "section", "rows", "columns", "caption"),
             "figures": listed("figures", "section", "state", "caption")}, offset, max_chars)
    if version.kind == DIAGRAM:
        paged = _paged_lists(
            {"nodes": version.listed("nodes"),
             "edges": [e.data for e in version.elements("edge")],
             "labels": version.listed("labels"), "table_rows": version.listed("rows"),
             "mermaid": str(header.get("mermaid") or "").splitlines(keepends=True)},
            offset, max_chars)
        return {"derivation": header.get("derivation"), "review": header.get("review"),
                **paged, "mermaid": "".join(paged["mermaid"])}
    return {"counts": header.get("counts"),
            **_paged_lists({"sheets": listed("sheets", "name", "state", "rows", "headers"),
                            "notes": version.listed("notes")}, offset, max_chars)}


def _content(version: Version, element: Element, offset: int, max_chars: int) -> dict:
    data = element.data
    match element.type:
        case "record":
            return _whole(version, offset, max_chars)
        case "section":
            return _section(version, element, offset, max_chars)
        case "table":
            rows = [{"id": r["id"], "fields": r.get("fields")}
                    for r in version.rows_of_table(str(data["id"]))]
            return {"columns": data.get("columns"), "caption": data.get("caption"),
                    **_paged(rows, offset, max_chars), "pending_change": _pending(rows)}
        case "sheet":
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


def get(records_dir, clients_dir, record_id: str, client: str | None = None, offset: int = 0,
        max_chars: int = 40_000) -> dict:
    """One element of one version of a record, by id, as `client` sees the corpus.

    An id that resolves to nothing is an answer, `found: false` with the reason, and not an
    error. A client record that the context does not see is answered as one that is not there.
    """
    if offset < 0:
        raise ValueError("offset must not be negative")
    wanted = parse_id(record_id.strip())
    if wanted is None:
        return {"id": record_id, "found": False,
                "reason": "not a record id: use <namespace>/<doc|mapping|table|diagram>/<name>"
                          "@<version>, with #<element> for one element"}
    library = Library(record_roots(records_dir, clients_dir, client))
    try:
        version, element = library.resolve(wanted)
    except Unresolved as error:
        return {"id": record_id, "found": False, "reason": str(error)}
    versions = library.versions(wanted)
    found: dict = {
        "id": str(wanted), "found": True, "type": element.type, "record": version.record,
        "version": version.version, "versions": [v.version for v in versions],
        "newest_versions": [v.version for v in newest(versions)],
        "source_files": (version.header.get("source") or {}).get("files"),
    }
    if version.client is not None:
        found["client"] = version.client
    section = element.data.get("section") if version.kind == DOC else None
    if section:
        found["section"] = {"id": section, "title": version.section_title(section)}
    content = _content(version, element, offset, max_chars)
    return {**found, **{k: v for k, v in content.items() if v is not None}}
