"""The elements of records that can be placed: rows of a table or a sheet, sections and figures.

An element is read with the record reader of `hive.gen.records`, from the records of a job or of
the corpus. Records are masked when they are written, and every value is masked again here.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from hive.gen.records import (
    DIAGRAM,
    DOC,
    MAPPING,
    ROWS,
    TABLE,
    TEXT,
    Element,
    Library,
    RecordError,
    RecordId,
    Root,
    Unresolved,
    Version,
    locations,
    parse_id,
)
from hive.ingest import masking
from hive.ingest.bloat.rules import accepted
from hive.ingest.credentials import holds_credentials
from hive.ingest.excerpt import Sheet
from hive.ingest.placement import identifiers
from hive.ingest.placement.corpus import PlacementError

ROW, SHEET_ROW, SECTION, FIGURE = "row", "sheet row", "section", "figure"
_PLACEABLE = (ROW, SHEET_ROW, SECTION, FIGURE)


@dataclass(frozen=True)
class Item:
    """One element of one record, masked."""

    id: str
    type: str
    record: str
    section: str
    # {column: value} of a row. Empty for a section or a figure.
    fields: dict[str, str]
    # The text of a section or a figure. Empty for a row.
    text: str
    # The technical names of the element, and in how many elements of its record each stands.
    names: list[str]
    counts: Counter[str]
    # The file of the record that shows the element, and the source file that it came from.
    view: str
    source: str
    credential: bool

    @property
    def values(self) -> list[str]:
        return list(self.fields.values()) if self.fields else [self.text]


def job_library(job_directory: Path) -> Library:
    """The records of a job, which stand in its directory as they stand in a corpus."""
    return Library([Root(job_directory.resolve(), None)])


def filled_cells(fields: dict) -> dict[str, str]:
    shown = {" ".join(str(k).split()): " ".join(accepted(str(v)).split())
             for k, v in fields.items()}
    return {k: v for k, v in shown.items() if v}


def row_cells(version: Version) -> list[dict[str, str]]:
    """The filled cells of each row of a record, with every tracked change accepted."""
    return [filled_cells(row.get("fields") or {}) for row in version.rows
            if row.get("kind") != "header"]


def _section_text(version: Version, anchor: str) -> str:
    return accepted(version.section_text(anchor, subsections=False)).strip()


def _counts(version: Version, element_type: str) -> Counter[str]:
    if element_type in (ROW, SHEET_ROW):
        return identifiers.frequencies(identifiers.names(row.values()) for row in row_cells(version))
    return identifiers.frequencies(
        identifiers.names([_section_text(version, str(s.anchor))])
        for s in version.elements(SECTION))


def _masked(fields: dict[str, str]) -> dict[str, str]:
    """The cells of a row as a table, so that a column name marks the value below it."""
    if not fields:
        return {}
    (sheet,), _ = masking.sheets([Sheet("row", [list(fields), list(fields.values())])])
    return dict(zip(sheet.rows[0], sheet.rows[1], strict=True))


def _read(version: Version, element: Element) -> tuple[dict[str, str], str, str]:
    """The filled cells, the text and the section title of an element, as the record holds them."""
    data = element.data
    fields: dict[str, str] = {}
    text, section = "", ""
    if element.type in (ROW, SHEET_ROW):
        fields = filled_cells(data.get("fields") or {})
        section = (version.section_title(data.get("section")) if element.type == ROW
                   else str(data.get("sheet", "")))
    elif element.type == SECTION:
        text = _section_text(version, str(element.anchor))
        section = accepted(data.get("title") or "")
    else:
        held = [data.get("caption") or "", *(data.get("text") or ())]
        text = "\n".join(filter(None, (accepted(t).strip() for t in held)))
        section = version.section_title(data.get("section"))
    return fields, text, section


def _item(version: Version, element: Element, counts: dict[str, Counter[str]]) -> Item | None:
    cite = f"{version.cite}#{element.anchor}"
    fields, text, section = _read(version, element)
    if not (fields or text):
        return None
    guarded = [*fields, *fields.values(), section, *text.split("\n")]
    credential = holds_credentials(guarded)
    fields = _masked(fields)
    text = "\n".join(masking.lines(text.split("\n"))[0]) if text else ""
    found = identifiers.names(fields.values() if fields else [text])
    if element.type not in counts:
        counts[element.type] = _counts(version, element.type)
    sources = (version.header.get("source") or {}).get("files") or [version.record]
    shows = TEXT if version.kind == DOC else ROWS
    return Item(cite, element.type, version.record, masking.message(section), fields, text, found,
                counts[element.type], str(version.location.path.with_name(shows)),
                str(sources[0]), credential)


def _expanded(version: Version, element: Element) -> Iterator[Element]:
    """The elements that one id stands for: each row of a table or a sheet, else itself."""
    if element.type == "table":
        for row in version.rows_of_table(str(element.data["id"])):
            yield Element(ROW, version.anchor_of(row), row)
    elif element.type == "sheet":
        for row in version.rows_of_sheet(str(element.anchor)):
            if row.get("kind") != "header":
                yield Element(SHEET_ROW, version.anchor_of(row), row)
    else:
        yield element


def placeable(job_directory: Path) -> dict[str, dict[str, list[str]]]:
    """{the kind of a record: {the cite of each record of the job: the ids of the elements of the
    record that hold text to place}}. A record that holds none has nothing left to place."""
    root = Root(job_directory.resolve(), None)
    found: dict[str, dict[str, list[str]]] = {}
    for kind in (DOC, MAPPING, TABLE):
        records: dict[str, list[str]] = {}
        for location in locations(root, kind):
            version = Version(location)
            types = ("section", "table", "figure") if kind == DOC else ("sheet",)
            ids: list[str] = []
            for type_ in types:
                for element in version.elements(type_):
                    for each in _expanded(version, element):
                        if each.type in (ROW, SHEET_ROW) and each.data.get("kind") == "header":
                            continue
                        fields, text, _ = _read(version, each)
                        if fields or text:
                            ids.append(f"{version.cite}#{each.anchor}")
            records[version.cite] = ids
        found[kind] = records
    return found


def _resolve(libraries: list[Library], wanted: RecordId) -> tuple[Version, Element]:
    """The element from the first library that holds this version of its record."""
    holding = [library for library in libraries if library.versions(wanted)]
    if not holding:
        raise Unresolved(f"there is no record {wanted.record} in the job or in the corpus")
    exact = (library for library in holding
             if any(v.version == wanted.version for v in library.versions(wanted)))
    return next(exact, holding[0]).resolve(wanted)


def items(libraries: list[Library], ids: list[str]) -> list[Item]:
    """The elements that `ids` name, each once, in the order given. Every id is read before
    this returns, so that one bad id refuses the whole request."""
    found: dict[str, Item] = {}
    counts: dict[str, dict[str, Counter[str]]] = {}
    for given in ids:
        wanted = parse_id(str(given).strip())
        if wanted is None or wanted.anchor is None:
            raise PlacementError(
                f"{given!r} names no element. Give the id of a row, a section, a figure, a table "
                "or a sheet: <record>@<version>#<element>")
        if wanted.kind == DIAGRAM:
            raise PlacementError(f"{given}: an element of a diagram record cannot be placed yet")
        try:
            version, element = _resolve(libraries, wanted)
            held = counts.setdefault(version.cite, {})
            read = []
            for each in _expanded(version, element):
                if each.type not in _PLACEABLE:
                    raise PlacementError(
                        f"{given}: a {each.type} cannot be placed. Place a row, a section, a "
                        "figure, a table or a sheet")
                item = _item(version, each, held)
                if item is not None:
                    read.append(item)
            if not read:
                raise PlacementError(f"{given}: the element holds no text to place")
            for item in read:
                found.setdefault(item.id, item)
        except (Unresolved, RecordError) as error:
            raise PlacementError(f"{given}: {error}") from error
    if not found:
        raise PlacementError("name at least one element that holds text")
    return list(found.values())
