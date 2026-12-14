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
from collections.abc import Iterator, Sequence
from typing import Any, Literal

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
DEFAULT_AUTO_INLINE_MAX_BYTES = 16_000
RecordMode = Literal["auto", "outline", "full"]
TableFormat = Literal["markdown", "json"]
_VALID_MODES = ("auto", "outline", "full")
_VALID_TABLE_FORMATS = ("markdown", "json")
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


def _render_table_markdown(
    declared_columns: object,
    rows: Sequence[dict[str, Any]],
    offset: int,
    max_chars: int | None,
) -> tuple[str, list[dict[str, Any]], int | None]:
    """Render rows of a table as Markdown pipe table (>=3 cols or 1 col) or key: value bullets (2 cols)."""
    cols = _table_columns(declared_columns, rows)
    if not rows or offset >= len(rows):
        if len(cols) == 2 or not cols:
            return "", [], None
        header = "| " + " | ".join(_md_cell(c) for c in cols) + " |"
        sep = "|" + "|".join("---" for _ in cols) + "|"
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
                line = f"- {key}: {val}"
            elif key:
                line = f"- {key}"
            else:
                line = f"- {val}"
            added = len(line) + (1 if lines else 0)
            if page_rows and max_chars is not None and used + added > max_chars:
                break
            lines.append(line)
            page_rows.append(row)
            used += added
        reached = offset + len(page_rows)
        next_offset = reached if reached < len(rows) else None
        return "\n".join(lines), page_rows, next_offset

    header = "| " + " | ".join(_md_cell(c) for c in cols) + " |"
    sep = "|" + "|".join("---" for _ in cols) + "|"
    lines = [header, sep]
    used = len(header) + 1 + len(sep)
    for row in rows[offset:]:
        fields = row.get("fields") or {}
        line = "| " + " | ".join(_md_cell(fields.get(c, "")) for c in cols) + " |"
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
    auto_inline_max_bytes: int = DEFAULT_AUTO_INLINE_MAX_BYTES,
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
        if offset == 0 and text_bytes <= auto_inline_max_bytes and len(body) <= max_chars:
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
                f"{auto_inline_max_bytes} bytes). Pass mode='full' to read paged full text "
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
    max_chars: int,
) -> str:
    data = element.data
    if element.type == "section":
        title = str(data.get("title") or "").strip()
        label = f" ({title})" if title else ""
        body = _section_without_requested(version, anchor, requested_set)
        return f"=== {version.cite}#{anchor}{label} ===\n{body}"
    if element.type == "table":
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
    if element.type == "column row":
        cols = ", ".join(str(c) for c in (data.get("columns") or ()))
        return f"=== {version.cite}#{anchor} (Table columns) ===\n{cols}"
    if element.type == "row":
        fields = data.get("fields") or {}
        if table_format == "markdown":
            rendered = "\n".join(f"- {k}: {_collapse_cell(v)}" for k, v in fields.items())
        else:
            rendered = json.dumps(fields, ensure_ascii=False)
        return f"=== {version.cite}#{anchor} (Table row) ===\n{rendered}"
    if element.type == "figure":
        parts = []
        if data.get("caption"):
            parts.append(f"Caption: {data['caption']}")
        labels = [str(t) for t in (data.get("text") or ()) if str(t).strip()]
        if labels:
            parts.append("Text: " + "; ".join(labels))
        if not parts and data.get("reason"):
            parts.append(str(data["reason"]))
        return f"=== {version.cite}#{anchor} (Figure) ===\n" + "\n".join(parts)
    return f"=== {version.cite}#{anchor} ({element.type}) ===\n" + json.dumps(
        data, ensure_ascii=False, default=str
    )


def _multi_sections(
    version: Version,
    sections: Sequence[str],
    max_chars: int,
    *,
    table_format: TableFormat,
) -> dict[str, Any]:
    prefix = f"{version.cite}#"
    normalized: list[str] = []
    for raw in sections:
        cleaned = raw.strip()
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):]
        elif cleaned.startswith("#"):
            cleaned = cleaned[1:]
        if cleaned:
            normalized.append(cleaned)
    wanted_anchors = list(dict.fromkeys(normalized))

    resolved: list[tuple[str, Element]] = []
    unknown: list[str] = []
    for anchor in wanted_anchors:
        try:
            resolved.append((anchor, version.element(anchor)))
        except Unresolved:
            unknown.append(anchor)

    if not resolved:
        return {
            "found": False,
            "reason": f"unknown section/element id(s) in {version.cite}: {', '.join(unknown)}",
            "unknown_sections": unknown,
        }

    requested_set = {anchor for anchor, _ in resolved}
    parts: list[str] = []
    returned: list[str] = []
    truncated: list[str] = []
    has_table = False
    used = 0

    for idx, (anchor, element) in enumerate(resolved):
        if element.type in ("table", "row"):
            has_table = True
        block = _format_multi_element(
            version,
            anchor,
            element,
            requested_set=requested_set,
            table_format=table_format,
            max_chars=max_chars,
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
    return result


def _content(
    version: Version,
    element: Element,
    offset: int,
    max_chars: int,
    *,
    mode: RecordMode = "auto",
    table_format: TableFormat = "markdown",
    auto_inline_max_bytes: int = DEFAULT_AUTO_INLINE_MAX_BYTES,
) -> dict:
    data = element.data
    match element.type:
        case "record":
            return _whole(
                version,
                offset,
                max_chars,
                mode=mode,
                auto_inline_max_bytes=auto_inline_max_bytes,
            )
        case "section":
            return _section(version, element, offset, max_chars)
        case "table":
            return _table_content(version, element, offset, max_chars, table_format=table_format)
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
    auto_inline_max_bytes: int = DEFAULT_AUTO_INLINE_MAX_BYTES,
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
        version, element = library.resolve(wanted)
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
        auto_inline_max_bytes=auto_inline_max_bytes,
    )
    return {**found, **{k: v for k, v in content.items() if v is not None}}
