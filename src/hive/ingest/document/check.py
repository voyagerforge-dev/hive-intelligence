"""The record against the source: whatever the reader lost or damaged becomes an entry."""
from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from hive.ingest.document.figures import match
from hive.ingest.document.probe import Probe, SourceFigure, SourceNote
from hive.ingest.document.text import collapse, found, printable, squash

if TYPE_CHECKING:
    from hive.ingest.document.record import Builder


_LOST = "this text of the source is not in what the reader returned"
_NOT_RETURNED = "the reader did not return this picture: code found it in the source"
_NOT_TOLD_APART = ("the reader returned another number of drawings here than the source holds, "
                   "so which of them it returned is not known: code read this one from the source")


def check(built: Builder, source: Probe) -> None:
    counted = built.record.checked
    # Whatever the reader returned on any layer, as it reads with every tracked change accepted,
    # with no white space.
    read = "".join(squash(built.tracked.accepted(text)) for text in built.read)

    if source.headings is not None:
        for at, heading in enumerate(source.headings):
            if at not in built.matched:
                built.gap("section", "the reader returned no heading for this section",
                          text=printable(heading.title))
        counted["sections"] = [len(built.matched), len(source.headings)]

    if source.tables is not None:
        counted["table rows"] = _rows(built, source.tables)

    if source.paragraphs is not None:
        lost = [p for p in source.paragraphs if not found(squash(p), read)]
        for text in lost:
            built.gap("paragraph", _LOST, text=printable(text))
        counted["paragraphs"] = [len(source.paragraphs) - len(lost), len(source.paragraphs)]

    for kind, text in source.margins:
        if not found(squash(text), read):
            built.gap(kind, _LOST, text=printable(text))

    for text in source.placeholders:
        if not found(squash(text), read):
            built.left_out("slide placeholder",
                           "a slide number, date or footer placeholder that the reader skips",
                           text=printable(text))

    if source.notes is not None:
        counted["footnotes and endnotes"] = _notes(built, source.notes)

    if source.figures is not None:
        counted["figures"] = _figures(built, source.figures, source.figures_include_furniture)

    if source.pages is not None:
        empty = [n for n in range(1, source.pages + 1) if n not in built.pages]
        for number in empty:
            built.gap("page", f"nothing was read from page {number}")
        counted["pages"] = [source.pages - len(empty), source.pages]


def _holds(read: Sequence[str], cells: Sequence[str]) -> bool:
    """Every cell of the source row, as written, in this row of the record."""
    return all(any(found(cell, other) for other in read)
               for cell in map(collapse, cells) if cell)


def _boxed(table: Sequence[Sequence[str]], texts: str) -> bool:
    """A one-cell table is a box around text, which a reader may return as paragraphs."""
    return (len(table) == 1 and len(table[0]) == 1
            and all(found(collapse(line), texts) for line in table[0][0].split("\n")))


def _rows(built: Builder, tables: Sequence[Sequence[Sequence[str]]]) -> list[int]:
    # {(table, row): cells}, the tables of the body first, in reading order.
    rows = {(number, at): [collapse(built.tracked.accepted(cell)) for cell in row]
            for number, grid in enumerate((*built.grids, *built.grids_left_out))
            for at, row in enumerate(grid)}
    texts = "\x00".join(collapse(built.tracked.accepted(text)) for text in built.read)
    total = kept = 0
    for number, table in enumerate(tables):
        for at, cells in enumerate(table):
            total += 1
            if not any(cells):
                kept += 1
                continue
            # The row in the same place first, else any other. Each row of the record
            # answers for one row of the source.
            here = (number, at)
            match = here if here in rows and _holds(rows[here], cells) else next(
                (key for key, read in rows.items() if _holds(read, cells)), None)
            if match is not None:
                del rows[match]
            if match is not None or _boxed(table, texts):
                kept += 1
            else:
                built.gap("table row", "no row of the record holds every cell of this source row",
                          text=printable(" | ".join(map(collapse, cells))))
    return [kept, total]


def _notes(built: Builder, notes: Sequence[SourceNote]) -> list[int]:
    """Put each note that the reader returned into the section that refers to it."""
    returned = [squash(built.tracked.accepted(text)) for text in built.notes]
    # {note of the source: note of the reader}
    matched: dict[int, int] = {}
    # Equal texts first, then a note whose text the reader wrote more into.
    for equal in (True, False):
        for at, note in enumerate(notes):
            wanted = squash(note.text)
            for number, text in enumerate(returned):
                if (at not in matched and number not in matched.values()
                        and (wanted == text if equal else found(wanted, text))):
                    matched[at] = number
    kept = 0
    for at, note in enumerate(notes):
        if not note.referenced:
            built.left_out(note.kind, "nothing in the accepted document refers to this note",
                           text=printable(note.text))
        elif at in matched:
            built.place_note(note.kind, built.notes[matched[at]],
                             built.referring_section(note.after, note.citing))
        else:
            built.gap(note.kind, _LOST, text=printable(note.text))
            continue
        kept += 1
    built.notes = [t for number, t in enumerate(built.notes) if number not in matched.values()]
    return [kept, len(notes)]


def _figures(built: Builder, places: Sequence[SourceFigure], with_furniture: bool) -> list[int]:
    shown = [f for f in places if not (f.fallback or f.deleted)]
    for place in places:
        if place.fallback:
            reason = "a fallback copy for old readers of a picture that is read in its modern form"
        elif place.deleted:
            reason = "inside a tracked deletion: not part of the accepted document"
        else:
            continue
        built.left_out("figure", reason, anchor="copy-", source=place.media, sha256=place.sha256)
    unread = (_by_count(built, shown) if with_furniture else _by_content(built, shown))
    return [len(places) - unread, len(places)]


def _unknown(built: Builder, shown: int, count: int) -> None:
    for _ in range(count):
        built.gap("missing figure",
                  f"the source holds {shown} pictures and the reader returned "
                  f"{len(built.returned) + built.furniture_pictures}: which one is missing is "
                  "not known")


def _by_count(built: Builder, shown: Sequence[SourceFigure]) -> int:
    """A web page names its pictures but does not hold them, and the reader puts those of its
    navigation on the furniture layer: only the counts can be compared."""
    count = max(0, len(shown) - len(built.record.figures) - built.furniture_pictures)
    _unknown(built, len(shown), count)
    return count


def _by_content(built: Builder, shown: Sequence[SourceFigure]) -> int:
    """Name the source picture of each figure, and make a figure of each picture that the
    reader missed. Where it is not known which drawing the reader missed, each metafile there
    whose text code reads becomes a figure, so that no text of one stays unread, and the
    figures of the reader that can only render those metafiles are left out. Returns how many
    are still unaccounted for."""
    figures = list(built.record.figures)
    matched = match([place.pixels for place in shown], built.returned,
                    [_source_place(built, place) for place in shown],
                    [_reader_place(built, str(figure["section"])) for figure in figures],
                    [place.metafile for place in shown])
    for number, at in matched.pairs.items():
        place = shown[at]
        if place.sha256 is not None:
            figures[number]["source"] = {"part": place.media, "sha256": place.sha256}
    unread = 0
    for at in matched.missing:
        place = shown[at]
        if place.sha256 is None:
            what = f"a {place.media}" if place.graphic else f"the picture {place.media}"
            built.gap("missing figure",
                      f"the reader did not return {what} of the source, and the file holds no "
                      "picture of it that code can read")
            unread += 1
            continue
        _recover(built, place, _NOT_RETURNED)
    for unsure in matched.unsure:
        others = 0
        for at in unsure.drawings:
            if shown[at].metafile:
                _recover(built, shown[at], _NOT_TOLD_APART)
            else:
                others += 1
        _unknown(built, len(shown), min(others, unsure.missing))
        unread += min(others, unsure.missing)
        for number in unsure.renderings:
            built.rendering_left_out(figures[number])
        built.record.mixed_places += not unsure.renderings
    return unread


def _recover(built: Builder, place: SourceFigure, why: str) -> None:
    built.recovered_figure({"part": place.media, "sha256": place.sha256},
                           _position(built, place), why)


def _source_place(built: Builder, place: SourceFigure) -> int | None:
    """The slide, or the last matched heading, that a source picture stands under."""
    if built.fmt == "pptx":
        return place.slide
    return built.heading_before(place.after) if built.fmt == "docx" else None


def _reader_place(built: Builder, section: str) -> int | None:
    """The same for a figure of the reader, from the section that holds it."""
    sections = built.record.sections
    position = next((at for at, held in enumerate(sections) if held["id"] == section), -1)
    if built.fmt == "pptx":
        return next((held["slide"] for held in reversed(sections[:position + 1])
                     if "slide" in held), None)
    return built.heading_at(position) if built.fmt == "docx" else None


def _position(built: Builder, place: SourceFigure) -> int | None:
    """The position of the section that shows a source picture."""
    if place.slide is not None:
        return next((at for at, section in enumerate(built.record.sections)
                     if section.get("slide") == place.slide), None)
    if built.fmt != "docx":
        return None
    return built.referring_section(place.after, squash(place.citing))
