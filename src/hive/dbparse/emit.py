"""Render `Table`/`PlsqlObject` models into OKF `dbobject` markdown cards.

One card per object (design spec Sec. 4): a `table_card` (columns + PK/FK/
index/sequence/trigger sections) and a `plsql_card` (signature + full body).
Everything sourced from `COMMENT ON ...`/DDL text (comments, types, bodies) is
rendered **verbatim** -- this module never fabricates or normalizes it. The
two correctness hazards called out in the design are handled explicitly:

- A comment containing `|` would otherwise break a markdown table row, so
  `|` is escaped to `\\|` when a comment is placed in the Columns table.
- Frontmatter is emitted with `yaml.safe_dump` (the same library hive-serve's
  loader uses to parse it back with `yaml.safe_load`), so a comment containing
  a `:` or other YAML-special character is always quoted/escaped correctly
  instead of hand-rolled and risking invalid YAML.
"""

from __future__ import annotations

import re

import yaml

from hive.dbparse.model import Column, PlsqlObject, Table

# Canonical dialect order for `platform:` frontmatter and derived source paths.
_DIALECT_ORDER = ("oracle", "db2", "mysql")
_DIALECT_DIR = {"oracle": "Oracle", "db2": "DB2"}
_UNSAFE_SEGMENT = re.compile(r"[^\w.-]+")

_MISSING_TYPE = "n/a"  # column absent from that dialect


DEFAULT_PRODUCT = "db"


def safe_path_segment(name: str) -> str:
    """Turn a schema or table identifier into a safe single path segment."""
    cleaned = _UNSAFE_SEGMENT.sub("_", name.strip()).strip(".")
    if not cleaned or cleaned in {".", ".."}:
        raise ValueError(f"hive dbparse: unsafe path segment {name!r}")
    return cleaned


def card_id(obj: Table | PlsqlObject, product: str = DEFAULT_PRODUCT) -> str:
    """`<product>/db/tables/<NAME>` (or `<product>/db/tables/<SCHEMA>/<NAME>` when schema-scoped)
    for a `Table`, `<product>/db/plsql/<NAME>` otherwise.

    The product names the corpus this schema belongs to. It is a run-level constant, so it
    is passed rather than inferred: a schema does not know which product it implements.
    """
    if isinstance(obj, Table):
        if obj.schema:
            return (
                f"{product}/db/tables/{safe_path_segment(obj.schema)}/"
                f"{safe_path_segment(obj.name)}"
            )
        return f"{product}/db/tables/{obj.name}"
    if isinstance(obj, PlsqlObject):
        return f"{product}/db/plsql/{obj.name}"
    raise TypeError(f"hive dbparse: card_id: unsupported object type {type(obj)!r}")


def _platform(dialects: set[str]) -> list[str]:
    return [d for d in _DIALECT_ORDER if d in dialects]


def _frontmatter(fields: dict) -> str:
    dumped = yaml.safe_dump(fields, sort_keys=False, default_flow_style=False, allow_unicode=True)
    return f"---\n{dumped}---\n"


def _esc_cell(text: str) -> str:
    """Escape `|` and newlines so a cell value cannot break a markdown table row."""
    return text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").replace("|", "\\|")


def _is_mysql_only(t: Table) -> bool:
    return t.dialects == {"mysql"}


# ---------------------------------------------------------------------------
# Table cards
# ---------------------------------------------------------------------------


def _table_title(t: Table) -> str:
    if t.schema:
        base = f"{t.schema}.{t.name}"
        if t.snapshot:
            base = f"{base} ({t.snapshot})"
        return f"{base}: {t.comment}" if t.comment else base
    return f"{t.name}: {t.comment}" if t.comment else t.name


def _table_tags(t: Table) -> list[str]:
    if t.schema or _is_mysql_only(t):
        tags = ["table"]
        for tag in (t.module, "mysql"):
            if tag and tag not in tags:
                tags.append(tag)
        if t.snapshot:
            snap_tag = f"snapshot:{t.snapshot}"
            if snap_tag not in tags:
                tags.append(snap_tag)
        return tags
    return ["table", t.module]


def _table_sources(t: Table) -> list[str]:
    """The real file(s) `t` was read from, when the runner set them; else a
    synthesized `<module>.sql` path (correct for tables, since a module's
    `.sql` file *is* named after the module -- see `_plsql_sources` for why
    PL/SQL cards can't use the same synthesis)."""
    if t.source_files:
        return list(t.source_files)
    return [
        f"{_DIALECT_DIR[d]}/DBScripts/Product/{t.module}.sql"
        for d in _DIALECT_ORDER
        if d in t.dialects and d in _DIALECT_DIR
    ]


def _table_related(t: Table, product: str) -> list[str]:
    related: list[str] = []
    for _col, ref_table, _ref_col in t.fks:
        rid = f"{product}/db/tables/{ref_table}"
        if rid not in related:
            related.append(rid)
    return related


def _table_frontmatter(t: Table, product: str) -> dict:
    fm: dict = {
        "type": "dbobject",
        "kind": "table",
        "title": _table_title(t),
        "description": t.comment,
        "product": product,
        "module": t.module,
    }
    if t.schema:
        fm["schema"] = t.schema
        fm["table"] = t.name
    if t.snapshot:
        fm["snapshot"] = t.snapshot
    fm["platform"] = _platform(t.dialects)
    fm["tags"] = _table_tags(t)
    fm["related"] = _table_related(t, product)
    fm["sources"] = _table_sources(t)
    return fm


def _type_cell(type_text: str | None) -> str:
    return type_text if type_text else _MISSING_TYPE


def _column_row(c: Column, pk: list[str]) -> str:
    null = "NOT NULL" if c.not_null else ""
    key = "PK" if c.name in pk else ""
    return (
        f"| {c.name} | {_type_cell(c.type_oracle)} | {_type_cell(c.type_db2)} | "
        f"{null} | {key} | {_esc_cell(c.comment)} |"
    )


def _mysql_column_row(c: Column, pk: list[str]) -> str:
    null = {True: "NOT NULL", False: "NULL", None: ""}[c.not_null]
    key = c.key or ("PRI" if c.name in pk else "")
    return (
        f"| {_esc_cell(c.name)} | {_esc_cell(_type_cell(c.type_mysql))} | {null} | "
        f"{_esc_cell(key)} | {_esc_cell(c.default)} | {_esc_cell(c.extra)} | "
        f"{_esc_cell(c.comment)} |"
    )


def _columns_table(t: Table) -> str:
    if _is_mysql_only(t):
        lines = [
            "| Column | Type | Null | Key | Default | Extra | Comment |",
            "|---|---|---|---|---|---|---|",
        ]
        lines.extend(_mysql_column_row(c, t.pk) for c in t.columns)
        return "\n".join(lines)
    lines = [
        "| Column | Oracle type | DB2 type | Null | Key | Description |",
        "|---|---|---|---|---|---|",
    ]
    lines.extend(_column_row(c, t.pk) for c in t.columns)
    return "\n".join(lines)


def _pk_section(t: Table) -> str:
    if t.pk:
        return ", ".join(t.pk)
    return "unknown" if any(c.key is None for c in t.columns) else "none"


def _fks_section(t: Table, product: str) -> str:
    if not t.fks:
        return "none"
    return "\n".join(
        f"{col} → {ref_table}({ref_col})   → {product}/db/tables/{ref_table}"
        for col, ref_table, ref_col in t.fks
    )


def _indexes_section(t: Table) -> str:
    if not t.indexes:
        return "none"
    lines = []
    for name, cols, unique in t.indexes:
        suffix = " [UNIQUE]" if unique else ""
        lines.append(f"{name} ({', '.join(cols)}){suffix}")
    return "\n".join(lines)


def _sequences_section(t: Table) -> str:
    return "\n".join(t.sequences) if t.sequences else "none"


def _triggers_section(t: Table, product: str) -> str:
    if not t.triggers:
        return "none"
    return "\n".join(f"{name} → {product}/db/plsql/{name}" for name in t.triggers)


def table_card(t: Table, product: str = DEFAULT_PRODUCT) -> str:
    """Render `t` as an OKF `dbobject`/`table` markdown card (design Sec. 4.1)."""
    if _is_mysql_only(t):
        heading_name = f"{t.schema}.{t.name}" if t.schema else t.name
        meta_parts = ["table"]
        if t.schema:
            meta_parts.append(f"schema {t.schema}")
        elif t.module:
            meta_parts.append(f"module {t.module}")
        if t.snapshot:
            meta_parts.append(f"snapshot {t.snapshot}")
        body_lines = [f"# {heading_name}  ({' · '.join(meta_parts)})", ""]
        if t.comment:
            body_lines.append(t.comment)
            body_lines.append("")
        body_lines += [
            "## Columns",
            _columns_table(t),
            "",
            "## Primary key",
            _pk_section(t),
            "",
        ]
        return _frontmatter(_table_frontmatter(t, product)) + "\n" + "\n".join(body_lines)

    body_lines = [f"# {t.name}  (table · module {t.module})", ""]
    if t.comment:
        body_lines.append(t.comment)
        body_lines.append("")
    body_lines += [
        "## Columns",
        _columns_table(t),
        "",
        "## Primary key",
        _pk_section(t),
        "",
        "## Foreign keys",
        _fks_section(t, product),
        "",
        "## Indexes",
        _indexes_section(t),
        "",
        "## Sequences",
        _sequences_section(t),
        "",
        "## Triggers",
        _triggers_section(t, product),
        "",
    ]
    return _frontmatter(_table_frontmatter(t, product)) + "\n" + "\n".join(body_lines)


# ---------------------------------------------------------------------------
# PL/SQL cards
# ---------------------------------------------------------------------------


def _plsql_header_text(o: PlsqlObject) -> str:
    """The unit's header comment verbatim, or `""` when it has none.

    Never falls back to the raw signature/CREATE text: `title`/`description`
    are `find_db_objects` search fields, so the DDL statement text would be
    noise there (the full signature and body already live in the card body).
    """
    return o.comment


def _plsql_title(o: PlsqlObject) -> str:
    """`NAME: <comment>` when a header comment exists, else `NAME (<kind>)`.
    Never embeds the raw signature/DDL text (search-field hygiene)."""
    if o.comment:
        return f"{o.name}: {o.comment}"
    return f"{o.name} ({o.kind})"


def _plsql_tags(o: PlsqlObject) -> list[str]:
    return ["plsql", o.kind, o.module]


def _plsql_sources(o: PlsqlObject) -> list[str]:
    """The real file(s) `o` was read from, when the runner set them. A
    PL/SQL unit's real file lives at `PLSQL_Objects/<file>.sql`, named per
    *file* (not necessarily per object) -- unlike a table's module file, this
    can't be reliably synthesized from `o.name`/`o.module` alone, so the
    fallback below is a best-effort guess only used when `source_files` is
    unset (e.g. in unit tests that build a `PlsqlObject` directly)."""
    if o.source_files:
        return list(o.source_files)
    return [
        f"{_DIALECT_DIR[d]}/DBScripts/Product/PLSQL_Objects/{o.name}.sql"
        for d in _DIALECT_ORDER
        if d in o.dialects
    ]


def _plsql_frontmatter(o: PlsqlObject, product: str) -> dict:
    return {
        "type": "dbobject",
        "kind": o.kind,
        "title": _plsql_title(o),
        "description": _plsql_header_text(o),
        "product": product,
        "module": o.module,
        "platform": _platform(o.dialects),
        "tags": _plsql_tags(o),
        "sources": _plsql_sources(o),
    }


def plsql_card(o: PlsqlObject, product: str = DEFAULT_PRODUCT) -> str:
    """Render `o` as an OKF `dbobject`/`<kind>` markdown card (design Sec. 4.2)."""
    body_lines = [
        f"# {o.name}  ({o.kind} · module {o.module})",
        "",
        "## Signature / spec",
        "```sql",
        o.signature,
        "```",
        "",
        "## Source (Oracle)",
        "```sql",
        o.body_oracle,
        "```",
        "",
        "## Source (DB2)",
    ]
    if o.body_db2:
        body_lines += ["```sql", o.body_db2, "```"]
    else:
        body_lines.append("Identical to Oracle.")
    body_lines.append("")
    return _frontmatter(_plsql_frontmatter(o, product)) + "\n" + "\n".join(body_lines)


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


def manifest_line(obj: Table | PlsqlObject, product: str = DEFAULT_PRODUCT) -> dict:
    """`{id, kind, module, product, title, description, tags}` for the manifest index."""
    if isinstance(obj, Table):
        row: dict = {
            "id": card_id(obj, product),
            "kind": "table",
            "module": obj.module,
            "product": product,
            "title": _table_title(obj),
            "description": obj.comment,
            "tags": _table_tags(obj),
        }
        if obj.schema:
            row["schema"] = obj.schema
        if obj.snapshot:
            row["snapshot"] = obj.snapshot
        return row
    if isinstance(obj, PlsqlObject):
        return {
            "id": card_id(obj, product),
            "kind": obj.kind,
            "module": obj.module,
            "product": product,
            "title": _plsql_title(obj),
            "description": _plsql_header_text(obj),
            "tags": _plsql_tags(obj),
        }
    raise TypeError(f"hive dbparse: manifest_line: unsupported object type {type(obj)!r}")
