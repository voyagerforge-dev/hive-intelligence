"""The native reader of spreadsheets: XLSX packages and delimited text, read directly.

Every cell is read as the file stores it, with no limit on rows, columns or characters, and the
dimension that a sheet declares is not trusted. A number keeps its stored value. A date reads as a
date and keeps its stored number. A formula keeps its stored result and its text.

Everything else that a package holds is an `Extra`: recorded when it is text (comments, shape
text, data validations, defined names), left out when it is not content of this workbook (page
headers, pivot caches, data connections), and a gap when it is content that nothing reads yet
(pictures, charts, macros, embedded objects). A part that this reader does not know is a gap too,
so nothing goes missing in silence.
"""
from __future__ import annotations

import codecs
import csv
import hashlib
import io
import math
import posixpath
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, time
from itertools import islice
from typing import IO, Any

from lxml import etree
from openpyxl.formula.translate import Translator
from openpyxl.styles.numbers import BUILTIN_FORMATS, is_date_format, is_timedelta_format
from openpyxl.utils.cell import column_index_from_string, get_column_letter, range_boundaries
from openpyxl.utils.datetime import MAC_EPOCH, WINDOWS_EPOCH, from_excel

from hive.ingest.ledger import GAP, LEFT_OUT, RECORDED

# A sheet of a large workbook is a few hundred megabytes of XML. More is a decompression bomb.
_PART_BYTES = 2 * 1024 * 1024 * 1024
CSV_SHEET = "(csv)"
_DELIMITERS = (",", ";", "\t", "|")
_SNIFFED_RECORDS = 200
_FIELD_CHARS = 2**31 - 1

_ESCAPE = re.compile(r"_x([0-9A-Fa-f]{4})_")
_INTEGER = re.compile(r"-?\d+")
_CELL_REFERENCE = re.compile(r"\$?([A-Za-z]{1,3})\$?(\d+)")

# Parts that describe how a workbook looks or is edited, and hold no content of their own. The
# definition of a table or a pivot table only repeats what cells hold.
_STRUCTURE = re.compile(
    r"\[Content_Types\]\.xml|\[trash\]/.*|.*_rels/[^/]*\.rels|docProps/.*|docMetadata/.*|"
    r"customXml/.*|customUI/.*|xl/(?:theme|printerSettings|webextensions|timelines|timelineCaches|"
    r"slicers|slicerCaches|namedSheetViews|featurePropertyBag|tables|pivotTables|persons|"
    r"ctrlProps)/.*|xl/pivotCache/pivotCacheDefinition\d*\.xml|xl/charts/(?:style|colors)\d*\.xml|"
    r"xl/(?:calcChain|metadata|styles|volatileDependencies)\.xml|xl/customProperty\d*\.bin|"
    r"xl/richData/(?!rdrichvalue\.xml).*")
# (pattern, kind, state, reason) of the parts that hold content that no part of this reader reads.
_CONTENT = tuple(
    (re.compile(pattern), kind, state, reason) for pattern, kind, state, reason in (
        (r"xl/media/.*", "picture", GAP, "a picture that no read part places is not read yet"),
        (r"xl/charts/.*", "chart", GAP, "a chart is not read yet"),
        (r"xl/diagrams/.*", "diagram", GAP, "a SmartArt graphic is not read yet"),
        (r"xl/embeddings/.*", "embedded object", GAP, "an embedded object is not read yet"),
        (r"xl/activeX/.*", "form control", GAP, "an ActiveX control is not read yet"),
        (r"xl/vbaProject.*\.bin", "macros", GAP, "macros are not read"),
        (r"xl/model/.*", "data model", GAP, "a data model is not read"),
        (r"xl/richData/rdrichvalue\.xml", "rich value", GAP,
         "the values of rich data types in cells are not read yet"),
        (r"xl/(?:connections\.xml|queryTables/.*)", "data connection", LEFT_OUT,
         "the definition of a data connection is not content of a sheet"),
        (r"xl/externalLinks/.*", "external link", LEFT_OUT,
         "cached values of another workbook are not content of a sheet"),
        (r"xl/pivotCache/pivotCacheRecords\d*\.xml", "pivot cache", LEFT_OUT,
         "a copy of the data that a pivot table was made from; the cells of the table are read"),
        (r"xl/revisions/.*", "revision history", LEFT_OUT,
         "the change history of a shared workbook is not content of a sheet"),
    ))


class SheetError(ValueError):
    """The file cannot be read whole, so no record is made of it."""


@dataclass(frozen=True)
class Comment:
    row: int
    column: int
    author: str
    text: str


@dataclass(frozen=True)
class Extra:
    """Something a workbook holds outside its cells. `sheet` counts from 0, `ref` is a cell or a
    range of that sheet."""

    kind: str
    state: str
    reason: str = ""
    sheet: int | None = None
    ref: str | None = None
    text: str | None = None
    sha256: str | None = None


@dataclass
class Sheet:
    name: str
    state: str = "visible"
    # {row: {column: text}}, both counted from 1. Only cells with a value.
    cells: dict[int, dict[int, str]] = field(default_factory=dict)
    # {(row, column): the stored number} of a cell that reads as a date or a time.
    raw: dict[tuple[int, int], str] = field(default_factory=dict)
    # {(row, column): number format} of a number whose format changes what a person sees.
    formats: dict[tuple[int, int], str] = field(default_factory=dict)
    formulas: dict[tuple[int, int], str] = field(default_factory=dict)
    # (first row, first column, last row, last column)
    merges: list[tuple[int, int, int, int]] = field(default_factory=list)
    hidden_rows: set[int] = field(default_factory=set)
    # (first, last) columns
    hidden_columns: list[tuple[int, int]] = field(default_factory=list)
    comments: list[Comment] = field(default_factory=list)
    links: dict[tuple[int, int], str] = field(default_factory=dict)


@dataclass
class Book:
    sheets: list[Sheet]
    extras: list[Extra] = field(default_factory=list)
    date1904: bool = False


def reference(row: int, column: int) -> str:
    return f"{get_column_letter(column)}{row}"


def _place(ref: str) -> tuple[int, int]:
    """(row, column) of a cell reference, also of the first cell of a range."""
    found = _CELL_REFERENCE.match(ref)
    if not found:
        raise SheetError(f"{ref!r} is not a cell reference")
    return int(found.group(2)), column_index_from_string(found.group(1).upper())


def unescape(text: str) -> str:
    """The characters that `_xHHHH_` stands for in a string of a workbook."""
    if "_x" not in text:
        return text
    plain = _ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)
    try:
        return plain.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeError:
        return text  # half of a pair stands for no character


def number_text(raw: str) -> str:
    """A stored number as the shortest text that reads back as the same value."""
    held = raw.strip()
    if _INTEGER.fullmatch(held):
        return held
    value = float(held)
    if not math.isfinite(value):
        return held
    if value.is_integer() and abs(value) < 2**63:
        return str(int(value))
    return repr(value)


def date_text(value: float, code: str, date1904: bool) -> str | None:
    """A serial number as the date, time or duration that its format shows, or None when it is
    out of the range of dates."""
    try:
        if is_timedelta_format(code):
            seconds = round(value * 86400)
            sign, seconds = ("-", -seconds) if seconds < 0 else ("", seconds)
            return f"{sign}{seconds // 3600}:{seconds // 60 % 60:02d}:{seconds % 60:02d}"
        if value < 0:
            return None
        read = from_excel(value, MAC_EPOCH if date1904 else WINDOWS_EPOCH)
    except (OverflowError, ValueError):
        return None
    if isinstance(read, time):
        return read.isoformat()
    if isinstance(read, datetime) and read.time() == time():
        return read.date().isoformat()
    return read.isoformat()


# -- the XML of a package -----------------------------------------------------------------------

def _local(element: Any) -> str:
    tag = element.tag
    return tag.rpartition("}")[2] if isinstance(tag, str) else ""


def _children(element: Any, name: str) -> Iterator[Any]:
    return (child for child in element if _local(child) == name)


def _child(element: Any, name: str) -> Any:
    return next(_children(element, name), None)


def _descendants(element: Any, name: str) -> Iterator[Any]:
    return (found for found in element.iter(etree.Element) if _local(found) == name)


def _related(element: Any, name: str = "id") -> str | None:
    """An attribute of the relationships namespace, such as `r:id`."""
    for key, value in element.attrib.items():
        space, _, local = key.rpartition("}")
        if local == name and space.endswith("relationships"):
            return str(value)
    return None


def _string(element: Any) -> str:
    """The text of a shared or inline string: its plain text and its runs, without the
    phonetic guide."""
    parts = []
    for child in element:
        name = _local(child)
        if name == "t":
            parts.append(child.text or "")
        elif name == "r":
            parts.extend(t.text or "" for t in _children(child, "t"))
    return unescape("".join(parts))


class _Package:
    def __init__(self, data: bytes):
        try:
            self.zip = zipfile.ZipFile(io.BytesIO(data))
        except (zipfile.BadZipFile, OSError) as error:
            raise SheetError(f"not a readable package: {type(error).__name__}") from error
        self.names = {i.filename for i in self.zip.infolist() if not i.is_dir()}
        # The parts that something has read or listed.
        self.read: set[str] = set()

    def open(self, name: str) -> IO[bytes]:
        if name not in self.names:
            raise SheetError(f"the package lacks the part {name}")
        if self.zip.getinfo(name).file_size > _PART_BYTES:
            raise SheetError(f"part {name} is larger than {_PART_BYTES} bytes")
        self.read.add(name)
        return self.zip.open(name)

    def bytes(self, name: str) -> bytes:
        with self.open(name) as stream:
            return stream.read()

    def elements(self, name: str, *wanted: str) -> Iterator[Any]:
        """Each element of a part with one of the names `wanted`, whole, one after another. Its
        content is freed once the caller moves on."""
        with self.open(name) as stream:
            try:
                events = etree.iterparse(
                    stream, events=("end",), tag=[f"{{*}}{w}" for w in wanted],
                    resolve_entities=False, no_network=True, huge_tree=True)
                checked = False
                for _, element in events:
                    if not checked:
                        _no_doctype(element, name)
                        checked = True
                    yield element
                    element.clear()
                    parent = element.getparent()
                    while parent is not None and element.getprevious() is not None:
                        del parent[0]
                if events.root is not None:
                    _no_doctype(events.root, name)
            except (etree.XMLSyntaxError, zipfile.BadZipFile, OSError, EOFError) as error:
                raise SheetError(f"part {name} cannot be read: {type(error).__name__}") from error

    def tree(self, name: str, recover: bool = False) -> Any:
        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True,
                                 recover=recover)
        try:
            root = etree.fromstring(self.bytes(name), parser)
        except (etree.XMLSyntaxError, zipfile.BadZipFile, OSError, EOFError) as error:
            raise SheetError(f"part {name} cannot be read: {type(error).__name__}") from error
        if root is None:
            raise SheetError(f"part {name} cannot be read: it holds no XML")
        _no_doctype(root, name)
        return root

    def relations(self, part: str) -> dict[str, tuple[str, str]]:
        """{relationship id: (the kind, the target part or address)}."""
        folder, name = posixpath.split(part)
        listing = posixpath.join(folder, "_rels", f"{name}.rels")
        if listing not in self.names:
            return {}
        found = {}
        for relation in _children(self.tree(listing), "Relationship"):
            target = relation.get("Target", "")
            if relation.get("TargetMode") != "External":
                target = (target.lstrip("/") if target.startswith("/")
                          else posixpath.normpath(posixpath.join(folder, target)))
            kind = relation.get("Type", "").rpartition("/")[2]
            found[relation.get("Id", "")] = (kind, target)
        return found


def _no_doctype(element: Any, part: str) -> None:
    # An Office part never declares a document type, and entities need one.
    if element.getroottree().docinfo.doctype:
        raise SheetError(f"part {part} declares a document type")


# -- XLSX ---------------------------------------------------------------------------------------

class _Xlsx:
    def __init__(self, data: bytes):
        self.package = _Package(data)
        self.book = Book([])
        self.strings: list[str] = []
        # The number format of each cell style.
        self.styles: list[str] = []
        self.persons: dict[str, str] = {}

    def extra(self, kind: str, state: str, reason: str = "", **more: Any) -> None:
        self.book.extras.append(Extra(kind, state, reason, **more))

    def read(self) -> Book:
        workbook = self._workbook_part()
        relations = self.package.relations(workbook)
        for kind, target in relations.values():
            if target not in self.package.names:
                continue
            if kind == "sharedStrings":
                self.strings = [_string(si) for si in self.package.elements(target, "si")]
            elif kind == "styles":
                self._read_styles(target)
        for name in sorted(self.package.names):
            if name.startswith("xl/persons/") and name.endswith(".xml"):
                for person in _children(self.package.tree(name), "person"):
                    self.persons[person.get("id", "")] = person.get("displayName", "")
        root = self.package.tree(workbook)
        properties = _child(root, "workbookPr")
        self.book.date1904 = (properties is not None
                              and properties.get("date1904") in ("1", "true"))
        listed = _child(root, "sheets")
        for entry in () if listed is None else _children(listed, "sheet"):
            name = unescape(entry.get("name", ""))
            kind, target = relations.get(_related(entry) or "", ("", ""))
            if kind == "worksheet":
                sheet = Sheet(name, entry.get("state", "visible"))
                self.book.sheets.append(sheet)
                self._read_sheet(sheet, len(self.book.sheets) - 1, target)
            else:
                self.extra("chart sheet", GAP, f"a sheet of the kind {kind or 'unknown'} is not "
                           "read yet", text=name)
                self._skip(target)
        for names in _children(root, "definedNames"):
            for defined in _children(names, "definedName"):
                label = defined.get("name", "")
                if not label.startswith("_xl"):  # print areas, filters and chart caches
                    self.extra("defined name", RECORDED, text=f"{label} = {defined.text or ''}")
        self._account()
        return self.book

    def _workbook_part(self) -> str:
        for kind, target in self.package.relations("").values():
            if kind == "officeDocument":
                return target
        return "xl/workbook.xml"

    def _skip(self, part: str) -> None:
        """Mark a part and all that it refers to as listed."""
        pending = [part]
        while pending:
            current = pending.pop()
            if current in self.package.names and current not in self.package.read:
                self.package.read.add(current)
                pending.extend(t for _, t in self.package.relations(current).values())

    def _account(self) -> None:
        for name in sorted(self.package.names - self.package.read):
            if _STRUCTURE.fullmatch(name):
                continue
            for pattern, kind, state, reason in _CONTENT:
                if pattern.fullmatch(name):
                    digest = (hashlib.sha256(self.package.bytes(name)).hexdigest()
                              if kind == "picture" else None)
                    self.extra(kind, state, f"{reason}: {name}", sha256=digest)
                    break
            else:
                self.extra("unknown part", GAP,
                           f"a part of the package that this reader does not know: {name}")

    def _read_styles(self, part: str) -> None:
        root = self.package.tree(part)
        custom = {}
        for formats in _children(root, "numFmts"):
            for held in _children(formats, "numFmt"):
                custom[int(held.get("numFmtId", "0"))] = held.get("formatCode", "")
        for styles in _children(root, "cellXfs"):
            for xf in _children(styles, "xf"):
                number = int(xf.get("numFmtId", "0"))
                self.styles.append(custom.get(number) or BUILTIN_FORMATS.get(number, "General"))

    # -- a worksheet ----------------------------------------------------------------------------

    def _read_sheet(self, sheet: Sheet, number: int, part: str) -> None:
        relations = self.package.relations(part)
        shared: dict[str, tuple[str, str]] = {}
        links: list[tuple[str, str | None, str, str]] = []
        drawings: list[tuple[str, str]] = []
        row_number = 0
        wanted = ("row", "col", "mergeCell", "hyperlink", "headerFooter", "dataValidation",
                  "drawing", "legacyDrawing", "legacyDrawingHF")
        for element in self.package.elements(part, *wanted):
            name = _local(element)
            if name == "row":
                row_number = int(element.get("r") or row_number + 1)
                if element.get("hidden") in ("1", "true"):
                    sheet.hidden_rows.add(row_number)
                self._read_row(sheet, number, element, row_number, shared)
            elif name == "col":
                if element.get("hidden") in ("1", "true"):
                    sheet.hidden_columns.append(
                        (int(element.get("min", "1")), int(element.get("max", "1"))))
            elif name == "mergeCell":
                left, top, right, bottom = range_boundaries(element.get("ref", ""))
                sheet.merges.append((int(top), int(left), int(bottom), int(right)))
            elif name == "hyperlink":
                links.append((element.get("ref", ""), _related(element),
                              element.get("location", ""), element.get("tooltip", "")))
            elif name == "headerFooter":
                self._read_margins(element, number)
            elif name == "dataValidation":
                self._read_validation(element, number)
            else:
                drawings.append((name, _related(element) or ""))
        for ref, relation, location, tooltip in links:
            target = relations.get(relation or "", ("", ""))[1]
            if location:
                target = f"{target}#{location}"
            if target:
                sheet.links[_place(ref)] = target
            if tooltip:
                self.extra("link tooltip", RECORDED, sheet=number, ref=ref, text=tooltip)
        self._read_comments(sheet, number, relations)
        for name, relation in drawings:
            target = relations.get(relation, ("", ""))[1]
            if target not in self.package.names:
                continue
            if name == "drawing":
                self._read_drawing(number, target)
            else:
                self._read_vml(number, target, margin=name == "legacyDrawingHF")

    def _read_row(self, sheet: Sheet, number: int, row: Any, row_number: int,
                  shared: dict[str, tuple[str, str]]) -> None:
        column = 0
        values: dict[int, str] = {}
        for cell in _children(row, "c"):
            ref = cell.get("r")
            column = _place(ref)[1] if ref else column + 1
            place = (row_number, column)
            held, formula, inline = None, None, None
            for child in cell:
                name = _local(child)
                if name == "v":
                    held = child.text or ""
                elif name == "f":
                    formula = child
                elif name == "is":
                    inline = child
            if formula is not None:
                sheet.formulas[place] = self._formula(formula, reference(*place), shared)
                # openpyxl writes an empty `<v>` for a formula that nothing has calculated.
                # Only a string result can be empty.
                if inline is None and (held is None or not held and cell.get("t") != "str"):
                    self.extra("formula", GAP, "a formula with no stored result", sheet=number,
                               ref=reference(*place), text=sheet.formulas[place])
            try:
                text = self._value(sheet, place, cell, held, inline)
            except (ValueError, IndexError) as error:
                raise SheetError(
                    f"cell {reference(*place)} of sheet {number + 1} cannot be read: "
                    f"{type(error).__name__}") from error
            if text:
                values[column] = text
        if values:
            sheet.cells.setdefault(row_number, {}).update(values)

    def _value(self, sheet: Sheet, place: tuple[int, int], cell: Any, held: str | None,
               inline: Any) -> str:
        kind = cell.get("t", "n")
        if kind == "inlineStr":
            return "" if inline is None else _string(inline)
        if not held:
            return ""
        if kind == "s":
            index = int(held)
            if index < 0:
                raise IndexError(index)
            return self.strings[index]
        if kind == "b":
            return "TRUE" if held.strip() in ("1", "true") else "FALSE"
        if kind != "n":  # a string result of a formula, an error or an ISO date
            return unescape(held)
        style = int(cell.get("s", "0"))
        code = self.styles[style] if style < len(self.styles) else "General"
        text = number_text(held)
        if is_date_format(code):
            shown = date_text(float(text), code, self.book.date1904)
            if shown is not None:
                sheet.raw[place] = text
                return shown
        if code not in ("General", "@"):
            sheet.formats[place] = code
        return text

    @staticmethod
    def _formula(element: Any, ref: str, shared: dict[str, tuple[str, str]]) -> str:
        text = element.text or ""
        kind = element.get("t")
        if kind == "dataTable":
            return f"=TABLE({element.get('r1', '')},{element.get('r2', '')})"
        if kind == "shared":
            group = element.get("si", "")
            if text:
                shared[group] = (ref, f"={text}")
            elif group in shared:
                origin, master = shared[group]
                try:
                    return str(Translator(master, origin=origin).translate_formula(ref))
                except Exception:  # noqa: BLE001 - a formula that cannot be moved keeps its source
                    return f"{master} (shared from {origin})"
            else:
                return f"=(shared formula {group})"
        return f"={text}"

    def _read_margins(self, element: Any, number: int) -> None:
        for child in element:
            name = _local(child)
            if child.text:
                kind = "page header" if name.endswith("Header") else "page footer"
                self.extra(kind, LEFT_OUT, f"a {kind} of the printed sheet", sheet=number,
                           text=unescape(child.text))

    def _read_validation(self, element: Any, number: int) -> None:
        ref = element.get("sqref") or next(
            (e.text or "" for e in _children(element, "sqref")), "")
        formulas = []
        for name in ("formula1", "formula2"):
            held = _child(element, name)
            if held is None:
                continue
            nested = _child(held, "f")  # the form of the Excel 2010 extension
            formulas.append((held if nested is None else nested).text or "")
        lines = [f"{element.get('type', 'any')}: {' .. '.join(formulas)}"]
        lines += [unescape(v) for name in ("promptTitle", "prompt", "errorTitle", "error")
                  if (v := element.get(name))]
        self.extra("data validation", RECORDED, sheet=number, ref=ref, text="\n".join(lines))

    def _read_comments(self, sheet: Sheet, number: int,
                       relations: dict[str, tuple[str, str]]) -> None:
        parts = [(kind, target) for kind, target in relations.values()
                 if kind in ("comments", "threadedComment") and target in self.package.names]
        threaded: list[Comment] = []
        for kind, target in parts:
            if kind != "threadedComment":
                continue
            for held in _children(self.package.tree(target), "threadedComment"):
                row, column = _place(held.get("ref", ""))
                text = _child(held, "text")
                threaded.append(Comment(row, column, self.persons.get(held.get("personId", ""), ""),
                                        unescape((text.text or "") if text is not None else "")))
        replaced = {(c.row, c.column) for c in threaded}
        for kind, target in parts:
            if kind != "comments":
                continue
            root = self.package.tree(target)
            authors = [a.text or "" for listed in _children(root, "authors")
                       for a in _children(listed, "author")]
            for held in _descendants(root, "comment"):
                row, column = _place(held.get("ref", ""))
                body = _child(held, "text")
                text = "" if body is None else _string(body)
                if (row, column) in replaced:
                    self.extra("comment copy", LEFT_OUT,
                               "a copy of a threaded comment that Excel keeps for old readers",
                               sheet=number, ref=reference(row, column), text=text)
                    continue
                at = int(held.get("authorId", "0"))
                author = authors[at] if 0 <= at < len(authors) else ""
                sheet.comments.append(Comment(row, column, author, text))
        sheet.comments.extend(threaded)

    # -- drawings -------------------------------------------------------------------------------

    def _read_drawing(self, number: int, part: str) -> None:
        relations = self.package.relations(part)
        for anchor in self.package.tree(part):
            for holder in self._chosen(anchor):
                start = _child(anchor, "from")
                ref = None
                if start is not None:
                    row, column = _child(start, "row"), _child(start, "col")
                    if row is not None and column is not None:
                        ref = reference(int(row.text or 0) + 1, int(column.text or 0) + 1)
                self._read_object(number, ref, holder, relations)

    def _chosen(self, element: Any) -> Iterator[Any]:
        """The objects that an anchor or a group holds. Of a part that a file writes twice, for
        new and for old readers, the first form."""
        for child in element:
            name = _local(child)
            if name == "AlternateContent":
                form = next((c for c in child if _local(c) in ("Choice", "Fallback")), None)
                if form is not None:
                    yield from self._chosen(form)
            elif name in ("sp", "cxnSp", "pic", "graphicFrame", "grpSp", "contentPart"):
                yield child

    def _read_object(self, number: int, ref: str | None, element: Any,
                     relations: dict[str, tuple[str, str]]) -> None:
        name = _local(element)
        where: dict[str, Any] = {"sheet": number, "ref": ref}
        if name == "grpSp":
            for child in self._chosen(element):
                self._read_object(number, ref, child, relations)
        elif name in ("sp", "cxnSp"):
            paragraphs = []
            for paragraph in _descendants(element, "p"):
                paragraphs.append("".join(
                    "\n" if _local(e) == "br" else (e.text or "")
                    for e in paragraph.iter(etree.Element) if _local(e) in ("t", "br")))
            text = "\n".join(paragraphs).strip()
            if text:
                self.extra("shape text", RECORDED, text=text, **where)
            else:
                self.extra("shape", GAP, "a shape or connector without text: the drawing is not "
                           "read yet", **where)
        elif name == "pic":
            blip = next(_descendants(element, "blip"), None)
            relation = None if blip is None else _related(blip, "embed")
            target = relations.get(relation or "", ("", ""))[1]
            digest = (hashlib.sha256(self.package.bytes(target)).hexdigest()
                      if target in self.package.names else None)
            self.extra("picture", GAP, "a picture is not read yet", sha256=digest, **where)
        elif name == "graphicFrame":
            data = next(_descendants(element, "graphicData"), None)
            uri = "" if data is None else str(data.get("uri", ""))
            kind = ("chart" if "chart" in uri else "diagram" if "diagram" in uri else "graphic")
            self.extra(kind, GAP, f"a {kind} is not read yet", **where)
            for reference_ in (() if data is None else data.iter(etree.Element)):
                for key, value in reference_.attrib.items():
                    if key.rpartition("}")[0].endswith("relationships"):
                        self._skip(relations.get(value, ("", ""))[1])
        else:
            self.extra("ink", GAP, "ink is not read yet", **where)

    def _read_vml(self, number: int, part: str, margin: bool) -> None:
        """The old drawing format: the boxes of comments, form controls and header pictures."""
        root = self.package.tree(part, recover=True)
        relations = self.package.relations(part)
        for shape in _descendants(root, "shape"):
            image = _child(shape, "imagedata")
            target = ""
            if image is not None:
                relation = next((v for k, v in image.attrib.items() if k.endswith("relid")), None)
                target = relations.get(relation or _related(image) or "", ("", ""))[1]
            digest = (hashlib.sha256(self.package.bytes(target)).hexdigest()
                      if target in self.package.names else None)
            if margin:
                self.extra("picture", LEFT_OUT, "a picture in a page header or footer",
                           sheet=number, sha256=digest)
                continue
            client = _child(shape, "ClientData")
            control = "" if client is None else str(client.get("ObjectType", ""))
            if control == "Note":
                continue  # the box of a comment, which the comments hold
            if control and control != "Pict":
                box = _child(shape, "textbox")
                label = " ".join("".join(box.itertext()).split()) if box is not None else ""
                self.extra("form control", GAP, f"a form control ({control}) is not read yet",
                           sheet=number, text=label or None)
            elif digest:
                self.extra("picture", GAP, "a picture is not read yet", sheet=number,
                           sha256=digest)


def read_xlsx(data: bytes) -> Book:
    """The workbook in `data`, an XLSX package."""
    try:
        return _Xlsx(data).read()
    except SheetError:
        raise
    except (ValueError, KeyError, TypeError, IndexError, zipfile.BadZipFile) as error:
        raise SheetError(f"the workbook cannot be read: {type(error).__name__}") from error


# -- delimited text -----------------------------------------------------------------------------

def decode(data: bytes) -> str:
    """The characters of a delimited file. No character is replaced or dropped."""
    wide = data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE))
    for encoding in ("utf-16",) if wide else ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise SheetError("the file is not text in UTF-8, UTF-16 or Windows-1252")


def _records(text: str, delimiter: str) -> Iterator[list[str]]:
    # The limit is a setting of the whole module, and the reader looks at it as it reads.
    csv.field_size_limit(_FIELD_CHARS)
    return csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)


def delimiter(text: str) -> str:
    """The delimiter that cuts the first records into the same number of fields most often."""
    best, score = ",", 0.0
    for candidate in _DELIMITERS:
        try:
            widths = [len(r) for r in islice(_records(text, candidate), _SNIFFED_RECORDS) if r]
        except csv.Error:
            continue
        if not widths:
            continue
        usual = max(set(widths), key=widths.count)
        found = (widths.count(usual) / len(widths)) ** 2 * min(usual - 1, 4)
        if found > score:
            best, score = candidate, found
    return best


def read_delimited(data: bytes) -> Book:
    """A CSV or TSV file as one sheet. A row is a record of the file, counted from 1."""
    text = decode(data)
    sheet = Sheet(CSV_SHEET)
    try:
        for number, record in enumerate(_records(text, delimiter(text)), 1):
            values = {column: value for column, value in enumerate(record, 1) if value}
            if values:
                sheet.cells[number] = values
    except csv.Error as error:
        raise SheetError(f"the delimited file cannot be read: {error}") from error
    return Book([sheet])
