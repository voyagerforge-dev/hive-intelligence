"""Deterministic parser for MySQL `information_schema.COLUMNS` spreadsheets and CSV exports.

Uses only Python's standard library (`zipfile`, streaming `xml.etree.ElementTree.iterparse`,
and `csv`) so `vf-hive-dbparse` adds zero third-party dependencies. Untrusted `.xlsx` members
are checked against byte limits and refused if they contain `<!DOCTYPE` before XML parsing.
"""

from __future__ import annotations

import csv
import io
import posixpath
import re
import sys
import zipfile
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO
from xml.etree import ElementTree

from hivedbparse.model import Column, Table

REQUIRED_COLUMNS = frozenset({"table_schema", "table_name", "column_name", "data_type"})
DEFAULT_SYSTEM_SCHEMAS = frozenset({"information_schema", "mysql", "performance_schema", "sys"})

# Safety caps for untrusted archives and exports.
MAX_CONTROL_PART_BYTES = 8 * 1024 * 1024
MAX_DATA_PART_BYTES = 512 * 1024 * 1024
MAX_CSV_BYTES = 512 * 1024 * 1024
HEADER_SCAN_ROWS = 10

_LENGTH_TYPES = frozenset({"char", "varchar", "binary", "varbinary"})
_PRECISION_TYPES = frozenset({"decimal", "numeric", "bit"})

_CELL_COL_RE = re.compile(r"([A-Za-z]+)")
_EXCEL_ESCAPE_RE = re.compile(r"_x([0-9A-Fa-f]{4})_")
_SHEET_NUM_RE = re.compile(r"xl/worksheets/sheet(\d+)\.xml$")
_DOCTYPE_MARKER = b"<!doctype"


class InfoSchemaError(ValueError):
    """Raised when an `information_schema.COLUMNS` input is invalid or unsafe."""


@dataclass
class InfoSchemaResult:
    tables: list[Table] = field(default_factory=list)
    sheets_scanned: int = 0
    catalog_sheets: list[str] = field(default_factory=list)
    skipped_sheets: list[str] = field(default_factory=list)
    rows_read: int = 0
    rows_skipped_system: int = 0
    skipped_system_schemas: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)


class _SafeXmlStream:
    """Bounded binary stream wrapper that refuses oversized parts and `<!DOCTYPE`."""

    def __init__(self, raw: IO[bytes], name: str, max_bytes: int) -> None:
        self._raw = raw
        self._name = name
        self._max_bytes = max_bytes
        self._read = 0
        self._tail = b""

    def read(self, size: int = -1) -> bytes:
        chunk_size = 65536 if size is None or size < 0 else size
        data = self._raw.read(chunk_size)
        if not data:
            return data
        self._read += len(data)
        if self._read > self._max_bytes:
            raise InfoSchemaError(
                f"XML member {self._name!r} exceeds limit of {self._max_bytes} bytes"
            )
        window = (self._tail + data).lower()
        if _DOCTYPE_MARKER in window:
            raise InfoSchemaError(f"XML member {self._name!r} declares a DOCTYPE")
        self._tail = data[-(len(_DOCTYPE_MARKER) - 1) :]
        return data


def _local(tag: str) -> str:
    return tag.rpartition("}")[2]


def _unescape_excel(text: str) -> str:
    if "_x" not in text:
        return text
    plain = _EXCEL_ESCAPE_RE.sub(lambda m: chr(int(m.group(1), 16)), text)
    try:
        return plain.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeError:
        return text


def _col_index(ref: str) -> int | None:
    match = _CELL_COL_RE.match(ref)
    if not match:
        return None
    idx = 0
    for ch in match.group(1).upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _open_safe_xml(
    archive: zipfile.ZipFile, name: str, max_bytes: int
) -> tuple[IO[bytes], _SafeXmlStream]:
    info = archive.getinfo(name)
    if info.file_size > max_bytes:
        raise InfoSchemaError(
            f"XML member {name!r} declares {info.file_size} bytes (limit {max_bytes})"
        )
    raw = archive.open(info, "r")
    return raw, _SafeXmlStream(raw, name, max_bytes)


def _read_xml_tree(archive: zipfile.ZipFile, name: str, max_bytes: int) -> ElementTree.Element:
    raw, stream = _open_safe_xml(archive, name, max_bytes)
    try:
        chunks: list[bytes] = []
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        raw.close()
    try:
        return ElementTree.fromstring(b"".join(chunks))
    except ElementTree.ParseError as exc:
        raise InfoSchemaError(f"invalid XML in {name!r}: {exc}") from exc


def _resolve_target(base_part: str, target: str) -> str:
    if target.startswith("/"):
        resolved = posixpath.normpath(target.lstrip("/"))
    else:
        directory = posixpath.dirname(base_part)
        resolved = posixpath.normpath(posixpath.join(directory, target))
    if resolved.startswith(("..", "/")):
        raise InfoSchemaError(f"unsafe relationship target {target!r}")
    return resolved


def _workbook_sheets(archive: zipfile.ZipFile) -> list[tuple[str, str]]:
    """Return `(sheet_name, member_path)` in workbook order."""
    names = set(archive.namelist())
    if "xl/workbook.xml" in names:
        wb_root = _read_xml_tree(archive, "xl/workbook.xml", MAX_CONTROL_PART_BYTES)
        rels: dict[str, str] = {}
        rels_part = "xl/_rels/workbook.xml.rels"
        if rels_part in names:
            rels_root = _read_xml_tree(archive, rels_part, MAX_CONTROL_PART_BYTES)
            for rel in rels_root:
                if _local(rel.tag) != "Relationship":
                    continue
                if rel.get("TargetMode") == "External":
                    continue
                rid = rel.get("Id", "")
                target = rel.get("Target", "")
                if rid and target:
                    rels[rid] = _resolve_target("xl/workbook.xml", target)

        sheets: list[tuple[str, str]] = []
        for elem in wb_root.iter():
            if _local(elem.tag) != "sheet":
                continue
            sheet_name = elem.get("name", "").strip() or f"sheet{len(sheets) + 1}"
            rid = ""
            for attr_key, attr_val in elem.attrib.items():
                if _local(attr_key) == "id":
                    rid = attr_val
                    break
            target_part = rels.get(rid, "")
            if target_part and target_part in names:
                sheets.append((sheet_name, target_part))
        if sheets:
            return sheets

    numbered: list[tuple[int, str]] = []
    for name in names:
        match = _SHEET_NUM_RE.fullmatch(name)
        if match:
            numbered.append((int(match.group(1)), name))
    return [(f"sheet{num}", part) for num, part in sorted(numbered)]


def _read_shared_strings(archive: zipfile.ZipFile, part: str) -> list[str]:
    """Stream `xl/sharedStrings.xml` and return the indexed string table."""
    strings: list[str] = []
    raw, stream = _open_safe_xml(archive, part, MAX_DATA_PART_BYTES)
    try:
        for _event, elem in ElementTree.iterparse(stream, events=("end",)):
            if _local(elem.tag) == "si":
                text_parts = [
                    node.text
                    for node in elem.iter()
                    if _local(node.tag) == "t" and node.text is not None
                ]
                strings.append(_unescape_excel("".join(text_parts)))
                elem.clear()
    except ElementTree.ParseError as exc:
        raise InfoSchemaError(f"invalid XML in {part!r}: {exc}") from exc
    finally:
        raw.close()
    return strings


def _cell_text(cell: ElementTree.Element, shared_strings: list[str]) -> str:
    kind = cell.get("t", "")
    if kind == "inlineStr":
        parts = [
            node.text
            for node in cell.iter()
            if _local(node.tag) == "t" and node.text is not None
        ]
        return _unescape_excel("".join(parts))

    v_text: str | None = None
    for child in cell:
        if _local(child.tag) == "v":
            v_text = child.text
            break
    if v_text is None:
        return ""
    if kind == "s":
        try:
            idx = int(v_text.strip())
        except ValueError as exc:
            raise InfoSchemaError(f"invalid shared string index {v_text!r}") from exc
        if 0 <= idx < len(shared_strings):
            return shared_strings[idx]
        raise InfoSchemaError(f"shared string index {idx} out of range")
    if kind == "b":
        return "TRUE" if v_text.strip() == "1" else "FALSE"
    if kind == "str":
        return _unescape_excel(v_text)
    return v_text


def _iter_xlsx_rows(
    archive: zipfile.ZipFile, part: str, shared_strings: list[str]
) -> Iterator[list[str]]:
    """Stream rows from one worksheet XML part."""
    raw, stream = _open_safe_xml(archive, part, MAX_DATA_PART_BYTES)
    try:
        for _event, elem in ElementTree.iterparse(stream, events=("end",)):
            if _local(elem.tag) != "row":
                continue
            cells: dict[int, str] = {}
            next_col = 0
            for child in elem:
                if _local(child.tag) != "c":
                    continue
                ref = child.get("r", "")
                col = _col_index(ref) if ref else None
                if col is None:
                    col = next_col
                next_col = col + 1
                cells[col] = _cell_text(child, shared_strings)
            elem.clear()
            if cells:
                width = max(cells) + 1
                yield [cells.get(i, "") for i in range(width)]
    except ElementTree.ParseError as exc:
        raise InfoSchemaError(f"invalid XML in {part!r}: {exc}") from exc
    finally:
        raw.close()


def _detect_csv_delimiter(sample_line: str) -> str:
    counts = {sep: sample_line.count(sep) for sep in (",", "\t", ";")}
    best = max(counts, key=lambda sep: counts[sep])
    return best if counts[best] > 0 else ","


def _iter_csv_rows(path: Path) -> Iterator[list[str]]:
    size = path.stat().st_size
    if size > MAX_CSV_BYTES:
        raise InfoSchemaError(f"CSV file {path.name!r} exceeds limit of {MAX_CSV_BYTES} bytes")
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252")
    first_non_empty = next((line for line in text.splitlines() if line.strip()), "")
    delimiter = _detect_csv_delimiter(first_non_empty)
    yield from csv.reader(io.StringIO(text), delimiter=delimiter)


def _find_header(rows: Iterator[list[str]]) -> dict[str, int] | None:
    """Scan up to `HEADER_SCAN_ROWS` non-empty rows for canonical `information_schema.COLUMNS`."""
    scanned = 0
    for row in rows:
        if not any(cell.strip() for cell in row):
            continue
        scanned += 1
        col_map: dict[str, int] = {}
        for idx, cell in enumerate(row):
            key = cell.strip().lower()
            if key and key not in col_map:
                col_map[key] = idx
        if REQUIRED_COLUMNS <= col_map.keys():
            return col_map
        if scanned >= HEADER_SCAN_ROWS:
            return None
    return None


def _get_cell(row: list[str], col_map: dict[str, int], name: str) -> str:
    idx = col_map.get(name)
    if idx is None or idx >= len(row):
        return ""
    return row[idx]


def _clean_nullable_value(raw: str) -> str:
    val = raw.strip()
    if not val or val == "NULL":
        return ""
    return val


def _parse_int_like(raw: str) -> int | None:
    val = _clean_nullable_value(raw)
    if not val:
        return None
    try:
        return int(val)
    except ValueError:
        try:
            as_float = float(val)
        except ValueError:
            return None
        return int(as_float) if as_float.is_integer() else None


def _format_mysql_type(row: list[str], col_map: dict[str, int]) -> str:
    col_type = _clean_nullable_value(_get_cell(row, col_map, "column_type"))
    if col_type:
        return col_type
    data_type = _clean_nullable_value(_get_cell(row, col_map, "data_type"))
    base = data_type.lower()
    if base in _LENGTH_TYPES:
        char_len = _parse_int_like(_get_cell(row, col_map, "character_maximum_length"))
        if char_len is not None:
            return f"{data_type}({char_len})"
    num_prec = _parse_int_like(_get_cell(row, col_map, "numeric_precision"))
    if base in _PRECISION_TYPES and num_prec is not None:
        num_scale = _parse_int_like(_get_cell(row, col_map, "numeric_scale"))
        if num_scale is not None:
            return f"{data_type}({num_prec},{num_scale})"
        return f"{data_type}({num_prec})"
    return data_type


@dataclass
class _TableAccum:
    schema: str
    name: str
    comment: str = ""
    rows: list[tuple[int, int, Column]] = field(default_factory=list)
    seen_columns: dict[str, Column] = field(default_factory=dict)
    sources: list[str] = field(default_factory=list)


def _consume_sheet_rows(
    rows: Iterator[list[str]],
    col_map: dict[str, int],
    source_label: str,
    skip_set: frozenset[str],
    tables: dict[tuple[str, str], _TableAccum],
    skipped_system_seen: set[str],
    result: InfoSchemaResult,
) -> None:
    row_seq = 0
    for row in rows:
        if not any(cell.strip() for cell in row):
            continue
        schema = _get_cell(row, col_map, "table_schema").strip()
        table_name = _get_cell(row, col_map, "table_name").strip()
        col_name = _get_cell(row, col_map, "column_name").strip()
        if not (schema and table_name and col_name):
            continue
        result.rows_read += 1
        if schema.lower() in skip_set:
            result.rows_skipped_system += 1
            skipped_system_seen.add(schema)
            continue

        row_seq += 1
        ordinal = _parse_int_like(_get_cell(row, col_map, "ordinal_position"))
        nullable_raw = _get_cell(row, col_map, "is_nullable").strip().upper()
        not_null = {"NO": True, "YES": False}.get(nullable_raw)
        col_key = None
        if "column_key" in col_map:
            col_key = _clean_nullable_value(_get_cell(row, col_map, "column_key")).upper()
        col_default = _clean_nullable_value(_get_cell(row, col_map, "column_default"))
        col_extra = _clean_nullable_value(_get_cell(row, col_map, "extra"))
        col_comment = _get_cell(row, col_map, "column_comment").strip()
        table_comment = _get_cell(row, col_map, "table_comment").strip()

        column = Column(
            name=col_name,
            not_null=not_null,
            comment=col_comment,
            type_mysql=_format_mysql_type(row, col_map) or None,
            key=col_key,
            default=col_default,
            extra=col_extra,
            ordinal_position=ordinal,
        )

        key = (schema, table_name)
        accum = tables.get(key)
        if accum is None:
            accum = _TableAccum(schema=schema, name=table_name, comment=table_comment)
            tables[key] = accum
        elif not accum.comment and table_comment:
            accum.comment = table_comment

        if source_label not in accum.sources:
            accum.sources.append(source_label)

        existing = accum.seen_columns.get(col_name)
        if existing is not None:
            same = (
                existing.type_mysql == column.type_mysql
                and existing.not_null == column.not_null
                and existing.key == column.key
                and existing.default == column.default
                and existing.extra == column.extra
                and existing.comment == column.comment
            )
            verdict = "identical" if same else "differs"
            result.duplicates.append(
                f"mysql {schema}.{table_name}.{col_name}: duplicate in {source_label} "
                f"-- {verdict}; kept first, deduped"
            )
            continue

        accum.seen_columns[col_name] = column
        sort_ord = ordinal if ordinal is not None else sys.maxsize
        accum.rows.append((sort_ord, row_seq, column))


def _is_xlsx_file(path: Path) -> bool:
    if path.suffix.lower() in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        return True
    with path.open("rb") as fh:
        head = fh.read(4)
    return head.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"))


def parse_info_schema(
    path: Path,
    *,
    skip_schemas: Collection[str] | None = DEFAULT_SYSTEM_SCHEMAS,
    snapshot: str = "",
) -> InfoSchemaResult:
    """Parse a MySQL `information_schema.COLUMNS` `.xlsx` or `.csv` export into `Table` models."""
    if not path.is_file():
        raise InfoSchemaError(f"information_schema input must name an existing file: {path}")

    skip_set = frozenset(s.strip().lower() for s in (skip_schemas or ()) if s.strip())
    result = InfoSchemaResult()
    accum_map: dict[tuple[str, str], _TableAccum] = {}
    skipped_system_seen: set[str] = set()

    if _is_xlsx_file(path):
        try:
            with zipfile.ZipFile(path, "r") as archive:
                names = set(archive.namelist())
                sheets = _workbook_sheets(archive)
                shared_strings: list[str] | None = None
                for sheet_name, part in sheets:
                    result.sheets_scanned += 1
                    if shared_strings is None:
                        if "xl/sharedStrings.xml" in names:
                            shared_strings = _read_shared_strings(archive, "xl/sharedStrings.xml")
                        else:
                            shared_strings = []
                    row_iter = _iter_xlsx_rows(archive, part, shared_strings)
                    col_map = _find_header(row_iter)
                    if col_map is None:
                        result.skipped_sheets.append(sheet_name)
                        continue
                    result.catalog_sheets.append(sheet_name)
                    _consume_sheet_rows(
                        row_iter,
                        col_map,
                        f"{path.name}#{sheet_name}",
                        skip_set,
                        accum_map,
                        skipped_system_seen,
                        result,
                    )
        except zipfile.BadZipFile as exc:
            raise InfoSchemaError(f"invalid XLSX archive {path.name!r}: {exc}") from exc
    else:
        result.sheets_scanned = 1
        row_iter = _iter_csv_rows(path)
        col_map = _find_header(row_iter)
        if col_map is None:
            result.skipped_sheets.append(path.name)
        else:
            result.catalog_sheets.append(path.name)
            _consume_sheet_rows(
                row_iter,
                col_map,
                path.name,
                skip_set,
                accum_map,
                skipped_system_seen,
                result,
            )

    if not result.catalog_sheets:
        raise InfoSchemaError(
            f"no MySQL information_schema.COLUMNS header found in {path.name!r} "
            f"(required columns: {', '.join(sorted(REQUIRED_COLUMNS))})"
        )

    result.skipped_system_schemas = sorted(skipped_system_seen, key=str.lower)

    tables: list[Table] = []
    for (_schema, _tname), accum in sorted(
        accum_map.items(), key=lambda kv: (kv[0][0].lower(), kv[0][1].lower(), kv[0][0], kv[0][1])
    ):
        ordered_cols = [col for _, _, col in sorted(accum.rows, key=lambda item: (item[0], item[1]))]
        pk = [col.name for col in ordered_cols if col.key == "PRI"]
        tables.append(
            Table(
                name=accum.name,
                module=accum.schema,
                comment=accum.comment,
                columns=ordered_cols,
                pk=pk,
                dialects={"mysql"},
                source_files=list(accum.sources),
                schema=accum.schema,
                snapshot=snapshot.strip(),
            )
        )
    result.tables = tables
    return result
