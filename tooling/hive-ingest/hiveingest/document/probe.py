"""What a source file holds, counted from the file itself and not from the reader's output.

The record is checked against this. For Word and PowerPoint it is the package XML, read as
the document looks with every tracked change accepted. For HTML it is the visible text, for
Markdown what a CommonMark parser shows, and for plain text every line. For PDF it is the number
of pages, and the lines of the text layer for the cleanup of gutter numbers. No model is involved
and nothing leaves the machine.
"""
from __future__ import annotations

import hashlib
import io
import json
import logging
import re
from collections.abc import Iterator
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from xml.etree import ElementTree

from markdown_it import MarkdownIt
from markdown_it.token import Token
from pypdf import PdfReader

from hiveingest.diagram.metafile import text_page
from hiveingest.document.text import SYMBOL, collapse
from hiveingest.images import Pixels, pixels
from hiveingest.opc import Package, PackageError, R, walk

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_V = "{urn:schemas-microsoft-com:vml}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
# What a reader of the accepted document does not see.
_REMOVED = frozenset({f"{_W}del", f"{_W}moveFrom"})
_SKIPPED_PLACEHOLDERS = frozenset({"sldNum", "dt", "ftr"})
# What Word writes into a notes part to draw the line above the notes.
_SEPARATORS = frozenset({"separator", "continuationSeparator", "continuationNotice"})


class ProbeError(ValueError):
    """The source cannot be counted, so a record of it could not be checked."""


@dataclass(frozen=True)
class Heading:
    title: str
    level: int


@dataclass(frozen=True)
class SourceFigure:
    """One place in the source that shows a picture, a chart or a SmartArt graphic."""

    media: str
    sha256: str | None = None
    fallback: bool = False
    deleted: bool = False
    graphic: bool = False
    # What a raster picture shows, to find it among the pictures of the reader.
    pixels: Pixels | None = None
    # An EMF or WMF picture with text that code reads. False for one with no readable text.
    metafile: bool = False
    # Where it stands: how many headings of a Word file come before it and the paragraph that
    # holds it, or the number of its slide.
    after: int = 0
    citing: str = ""
    slide: int | None = None


@dataclass(frozen=True)
class SourceNote:
    """A footnote or an endnote, and where the accepted document refers to it."""

    kind: str
    text: str
    referenced: bool = True
    # How many headings of the source come before the reference, and the paragraph that holds it.
    after: int = 0
    citing: str = ""


@dataclass(frozen=True)
class Probe:
    # None where the format cannot be counted that way.
    headings: tuple[Heading, ...] | None = None
    contents_titles: tuple[str, ...] = ()
    # The paragraphs of a table of contents, its title among them, as the source styles them.
    contents_entries: tuple[str, ...] = ()
    tables: tuple[tuple[tuple[str, ...], ...], ...] | None = None
    paragraphs: tuple[str, ...] | None = None
    # (kind, text) of page headers and footers.
    margins: tuple[tuple[str, str], ...] = ()
    # Slide numbers, dates and footers of a slide, which a reader may leave out.
    placeholders: tuple[str, ...] = ()
    figures: tuple[SourceFigure, ...] | None = None
    notes: tuple[SourceNote, ...] | None = None
    # HTML pictures in navigation or a footer come back on the furniture layer.
    figures_include_furniture: bool = False
    pages: int | None = None
    # The lines of the text layer of a PDF, in page order.
    lines: tuple[str, ...] = ()


def _figure(package: Package, target: str, **marks) -> SourceFigure:
    if target not in package.names:
        return SourceFigure(target, **marks)
    data = package.read(target)
    return SourceFigure(target, hashlib.sha256(data).hexdigest(), pixels=pixels(data),
                        metafile=text_page(data) is not None, **marks)


# -- Word ---------------------------------------------------------------------------------------

# A text box holds paragraphs of its own, and the VML copy of it holds them a second time.
_OWN_TEXT = _REMOVED | {f"{_MC}Fallback", f"{_W}txbxContent", f"{_W}pPr", f"{_W}rPr"}
_MARKS = {f"{_W}tab": " ", f"{_W}br": " ", f"{_W}cr": " ", f"{_W}noBreakHyphen": "-",
          f"{_W}sym": SYMBOL}


def _word_text(paragraph: ElementTree.Element) -> str:
    return collapse("".join(
        (node.text or "") if node.tag == f"{_W}t" else _MARKS.get(node.tag, "")
        for node in walk(paragraph, _OWN_TEXT)))


def _word_paragraphs(element: ElementTree.Element) -> list[str]:
    nodes = walk(element, _REMOVED | {f"{_MC}Fallback"})
    return [text for node in nodes if node.tag == f"{_W}p" for text in [_word_text(node)] if text]


def word_styles(package: Package, main: str) -> dict[str, tuple[str, int | None]]:
    """{style id: (name in lower case, outline level or None)}, with inherited levels."""
    part = next((target for kind, target in package.relations(main).values() if kind == "styles"),
                "word/styles.xml")
    if part not in package.names:
        return {}
    declared: dict[str, tuple[str, int | None, str | None]] = {}
    for style in package.xml(part).iter(f"{_W}style"):
        name = style.find(f"{_W}name")
        called = (name.get(f"{_W}val", "") if name is not None else "").casefold()
        outline = style.find(f"{_W}pPr/{_W}outlineLvl")
        base = style.find(f"{_W}basedOn")
        level = int(outline.get(f"{_W}val", "9")) if outline is not None else None
        numbered = re.fullmatch(r"heading (\d)", called)
        if level is None and numbered:
            level = int(numbered.group(1)) - 1
        declared[style.get(f"{_W}styleId", "")] = (
            called, level, base.get(f"{_W}val") if base is not None else None)

    def inherited(style: str | None, seen: set[str]) -> int | None:
        if style is None or style in seen or style not in declared:
            return None
        _, level, base = declared[style]
        return level if level is not None else inherited(base, seen | {style})

    return {sid: (name, inherited(sid, set())) for sid, (name, _, _) in declared.items()}


# Elements around paragraphs, rows and cells that add nothing of their own.
_WRAPPING = (f"{_W}sdt", f"{_W}sdtContent", f"{_W}customXml", f"{_W}ins", f"{_W}moveTo")


def _blocks(element: ElementTree.Element) -> Iterator[ElementTree.Element]:
    """The paragraphs and tables of the body itself, also inside content controls."""
    for child in element:
        if child.tag in (f"{_W}p", f"{_W}tbl"):
            yield child
        elif child.tag in _WRAPPING:
            yield from _blocks(child)


def _rows(table: ElementTree.Element) -> Iterator[ElementTree.Element]:
    for child in table:
        if child.tag == f"{_W}tr":
            yield child
        elif child.tag in _WRAPPING:
            yield from _rows(child)


def _cells(row: ElementTree.Element) -> Iterator[ElementTree.Element]:
    for child in row:
        if child.tag == f"{_W}tc":
            yield child
        elif child.tag in _WRAPPING:
            yield from _cells(child)


def _cell_text(cell: ElementTree.Element) -> str:
    """The cell's own paragraphs, one on each line. A table inside it is checked by paragraph."""
    nodes = walk(cell, _REMOVED | {f"{_MC}Fallback", f"{_W}tbl", f"{_W}txbxContent"})
    return "\n".join(t for n in nodes if n.tag == f"{_W}p" for t in [_word_text(n)] if t)


def _references(element: ElementTree.Element) -> Iterator[tuple[str, str]]:
    """(kind, relationship id or graphic name) of every picture shown under `element`."""
    if element.tag == f"{_A}blip":
        yield "image", element.get(f"{R}embed") or element.get(f"{R}link") or ""
    elif element.tag == f"{_V}imagedata":
        yield "image", element.get(f"{R}id") or ""
    elif element.tag == f"{_A}graphicData":
        kind = element.get("uri", "").rpartition("/")[2]
        if kind in ("chart", "diagram"):
            yield "graphic", "chart" if kind == "chart" else "SmartArt"


def _word_figures(package: Package, main: str, body: ElementTree.Element,
                  headings: dict[int, int] | None = None, after: int = 0,
                  citing: str = "") -> tuple[SourceFigure, ...]:
    """The pictures under `body`. `headings` says, for a block of the body, how many headings
    come before what it holds."""
    relations = package.relations(main)
    found: list[SourceFigure] = []

    def visit(element: ElementTree.Element, copies: frozenset[str], deleted: bool,
              after: int, citing: str) -> None:
        if headings is not None:
            after = headings.get(id(element), after)
        if element.tag == f"{_W}p":
            citing = _word_text(element) or citing
        where: dict[str, Any] = {"deleted": deleted, "after": after, "citing": citing}
        for kind, name in _references(element):
            if kind == "graphic":
                found.append(SourceFigure(name, graphic=True, **where))
            elif name in relations:
                found.append(_figure(package, relations[name][1], fallback=name in copies,
                                     **where))
        deleted = deleted or element.tag in _REMOVED
        modern: set[str] = set()
        for child in element:
            if child.tag == f"{_MC}Fallback":
                visit(child, copies | frozenset(modern), deleted, after, citing)
                continue
            if child.tag == f"{_MC}Choice":
                modern.update(name for node in child.iter() for _, name in _references(node))
            visit(child, copies, deleted, after, citing)

    visit(body, frozenset(), False, after, citing)
    return tuple(found)


def _cite(cited: dict[tuple[str, str], tuple[int, str]], block: ElementTree.Element,
          after: int) -> None:
    """Add the notes that `block` refers to: {(kind, id): (headings before, the paragraph)}."""
    pruned = _REMOVED | {f"{_MC}Fallback"}
    for paragraph in (block, *walk(block, pruned)):
        if paragraph.tag != f"{_W}p":
            continue
        for node in walk(paragraph, pruned | {f"{_W}txbxContent"}):
            for kind in ("footnote", "endnote"):
                if node.tag == f"{_W}{kind}Reference":
                    reference = (kind, node.get(f"{_W}id", ""))
                    cited.setdefault(reference, (after, _word_text(paragraph)))


def _word_notes(
    package: Package, main: str, cited: dict[tuple[str, str], tuple[int, str]],
    removed: set[tuple[str, str]],
) -> tuple[list[SourceNote], list[SourceFigure]]:
    """The footnotes, then the endnotes, and the pictures of those that are referred to.

    A note that only removed content refers to is part of that tracked change, not of the
    accepted document.
    """
    notes: list[SourceNote] = []
    figures: list[SourceFigure] = []
    for kind in ("footnote", "endnote"):
        for relation, part in package.relations(main).values():
            if relation != f"{kind}s" or part not in package.names:
                continue
            for note in package.xml(part).findall(f"{_W}{kind}"):
                if note.get(f"{_W}type") in _SEPARATORS:
                    continue
                name = (kind, note.get(f"{_W}id", ""))
                place = cited.get(name)
                if not place and name in removed:
                    continue
                if place:
                    figures.extend(_word_figures(package, part, note, after=place[0],
                                                 citing=place[1]))
                text = " ".join(_word_paragraphs(note))
                if text:
                    notes.append(SourceNote(kind, text, True, *place) if place
                                 else SourceNote(kind, text, referenced=False))
    return notes, figures


def word_parts(package: Package, main: str) -> list[tuple[str, str]]:
    """(kind, part) of the parts beside the body of a Word file that hold content."""
    kinds = ("header", "footer", "footnotes", "endnotes", "comments")
    return [(kind, part) for kind, part in package.relations(main).values()
            if kind in kinds and part in package.names]


def referred_parts(data: bytes) -> tuple[set[str], set[str]]:
    """(the parts of a Word file that content which stays refers to, those that removed content
    refers to). Removed content is a tracked deletion, the old place of a move, and a note that
    only one of these refers to. A note that nothing refers to is no content."""
    package = Package(data)
    main = package.main_part("word/document.xml")
    kept: set[str] = set()
    gone: set[str] = set()
    # (kind, id) of the notes that content which stays, and removed content, refer to.
    cited: set[tuple[str, str]] = set()
    uncited: set[tuple[str, str]] = set()

    def visit(element: ElementTree.Element, relations: dict[str, tuple[str, str]],
              removed: bool) -> None:
        removed = removed or element.tag in _REMOVED
        for kind in ("footnote", "endnote"):
            if element.tag == f"{_W}{kind}Reference":
                (uncited if removed else cited).add((kind, element.get(f"{_W}id", "")))
        for key, value in element.attrib.items():
            if key.startswith(R) and value in relations:
                (gone if removed else kept).add(relations[value][1])
        for child in element:
            visit(child, relations, removed)

    visit(package.xml(main), package.relations(main), False)
    for kind, part in word_parts(package, main):
        relations = package.relations(part)
        for child in package.xml(part):
            name = (child.tag.removeprefix(_W), child.get(f"{_W}id", ""))
            if kind not in ("footnotes", "endnotes") or name in cited:
                visit(child, relations, False)
            elif name in uncited:
                visit(child, relations, True)
    return kept, gone


def _word(data: bytes) -> Probe:
    package = Package(data)
    main = package.main_part("word/document.xml")
    body = package.xml(main).find(f"{_W}body")
    if body is None:
        raise ProbeError(f"{main} holds no body")
    styles = word_styles(package, main)
    headings: list[Heading] = []
    contents: list[str] = []
    entries: list[str] = []
    tables: list[tuple[tuple[str, ...], ...]] = []
    cited: dict[tuple[str, str], tuple[int, str]] = {}
    before: dict[int, int] = {}
    for block in _blocks(body):
        if block.tag == f"{_W}tbl":
            tables.append(tuple(tuple(_cell_text(c) for c in _cells(r)) for r in _rows(block)))
        else:
            text = _word_text(block)
            chosen = block.find(f"{_W}pPr/{_W}pStyle")
            name, level = styles.get(chosen.get(f"{_W}val", "") if chosen is not None else "",
                                     ("", None))
            outline = block.find(f"{_W}pPr/{_W}outlineLvl")
            if outline is not None:
                level = int(outline.get(f"{_W}val", "9"))
            if text and (name == "toc heading" or re.fullmatch(r"toc \d", name)):
                entries.append(text)
            if text and name == "toc heading":
                contents.append(text)
            elif text and level is not None and level < 9:
                headings.append(Heading(text, level + 1))
        # After the heading: a reference in a heading belongs to the section that it opens.
        _cite(cited, block, len(headings))
        before[id(block)] = len(headings)
    removed = {
        (kind, node.get(f"{_W}id", ""))
        for wrapper in body.iter() if wrapper.tag in _REMOVED
        for kind in ("footnote", "endnote") for node in wrapper.iter(f"{_W}{kind}Reference")}
    notes, note_figures = _word_notes(package, main, cited, removed)
    margins = [
        (f"page {kind}", text)
        for kind, target in package.relations(main).values()
        if kind in ("header", "footer") and target in package.names
        for text in _word_paragraphs(package.xml(target))
    ]
    return Probe(
        headings=tuple(headings), contents_titles=tuple(contents),
        contents_entries=tuple(entries), tables=tuple(tables),
        paragraphs=tuple(_word_paragraphs(body)), margins=tuple(dict.fromkeys(margins)),
        figures=(*_word_figures(package, main, body, before), *note_figures), notes=tuple(notes))


# -- PowerPoint ---------------------------------------------------------------------------------

def _slide_text(paragraph: ElementTree.Element) -> str:
    return collapse("".join(
        (node.text or "") if node.tag == f"{_A}t" else " " if node.tag == f"{_A}br" else ""
        for node in paragraph.iter()))


def _paragraphs_of(element: ElementTree.Element) -> list[str]:
    nodes = walk(element, frozenset({f"{_MC}Fallback"}))
    return [t for n in nodes if n.tag == f"{_A}p" for t in [_slide_text(n)] if t]


def _placeholder(shape: ElementTree.Element) -> str:
    found = shape.find(f"{_P}nvSpPr/{_P}nvPr/{_P}ph")
    return found.get("type", "") if found is not None else ""


def _slides(data: bytes) -> Probe:
    package = Package(data)
    paragraphs: list[str] = []
    placeholders: list[str] = []
    tables: list[tuple[tuple[str, ...], ...]] = []
    figures: list[SourceFigure] = []
    for number, name in enumerate(package.slides(), 1):
        slide = package.xml(name)
        relations = package.relations(name)
        for node in walk(slide, frozenset({f"{_MC}Fallback"})):
            if node.tag == f"{_P}sp":
                listed = placeholders if _placeholder(node) in _SKIPPED_PLACEHOLDERS else paragraphs
                listed.extend(_paragraphs_of(node))
            elif node.tag == f"{_A}tbl":
                rows = tuple(
                    tuple("\n".join(_paragraphs_of(c)) for c in row.findall(f"{_A}tc"))
                    for row in node.findall(f"{_A}tr"))
                tables.append(rows)
                paragraphs.extend(_paragraphs_of(node))
            elif node.tag == f"{_P}pic":
                figures.extend(
                    _figure(package, relations[rid][1], slide=number)
                    for blip in node.iter(f"{_A}blip")
                    for rid in [blip.get(f"{R}embed") or ""] if rid in relations)
        for kind, target in relations.values():
            if kind == "notesSlide" and target in package.names:
                for shape in package.xml(target).iter(f"{_P}sp"):
                    if _placeholder(shape) == "body":
                        paragraphs.extend(_paragraphs_of(shape))
    return Probe(tables=tuple(tables), paragraphs=tuple(paragraphs),
                 placeholders=tuple(placeholders), figures=tuple(figures))


# -- HTML, Markdown, text and PDF ---------------------------------------------------------------

class _Visible(HTMLParser):
    _HIDDEN = frozenset({"head", "script", "style", "template", "noscript", "svg"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.inside = 0
        self.texts: list[str] = []
        self.images: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self._HIDDEN:
            self.inside += 1
        elif tag == "img" and not self.inside:
            self.images.append(str(dict(attrs).get("src") or "")[:200])
        elif tag == "body":
            self.inside = 0

    def handle_endtag(self, tag):
        if tag in self._HIDDEN:
            self.inside = max(0, self.inside - 1)

    def handle_data(self, data):
        if not self.inside and collapse(data):
            self.texts.append(collapse(data))


def decoded(data: bytes) -> str:
    """The characters of a text file, whatever its encoding."""
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def _visible(markup: str) -> _Visible:
    parser = _Visible()
    parser.feed(markup)
    parser.close()
    return parser


def _html(data: bytes) -> Probe:
    page = _visible(decoded(data))
    return Probe(paragraphs=tuple(page.texts),
                 figures=tuple(SourceFigure(src) for src in page.images),
                 figures_include_furniture=True)


def _shown_inline(token: Token, images: list[str], in_cell: bool) -> str:
    parts = []
    for child in token.children or []:
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
        elif child.type == "image":
            images.append(str(child.attrGet("src") or "")[:200])
            parts.append(_shown_inline(child, images, in_cell))
        elif child.type == "html_inline":
            images.extend(_visible(child.content).images)
            # Docling keeps the tags that a table cell holds.
            if in_cell:
                parts.append(child.content)
    return collapse("".join(parts))


def _markdown(data: bytes) -> Probe:
    headings: list[Heading] = []
    tables: list[list[tuple[str, ...]]] = []
    paragraphs: list[str] = []
    images: list[str] = []
    row: list[str] | None = None
    heading = 0
    parser = MarkdownIt("commonmark").enable(["table", "strikethrough"])
    for token in parser.parse(decoded(data)):
        if token.type == "table_open":
            tables.append([])
        elif token.type == "tr_open":
            row = []
        elif token.type == "tr_close" and row is not None:
            tables[-1].append(tuple(row))
            row = None
        elif token.type == "heading_open":
            heading = int(token.tag[1:])
        elif token.type == "inline":
            text = _shown_inline(token, images, row is not None)
            if row is not None:
                row.append(text)
            elif text:
                paragraphs.append(text)
                if heading:
                    headings.append(Heading(text, heading))
            heading = 0
        elif token.type in ("fence", "code_block"):
            paragraphs.extend(t for line in token.content.split("\n") for t in [collapse(line)] if t)
        elif token.type == "html_block":
            block = _visible(token.content)
            paragraphs.extend(block.texts)
            images.extend(block.images)
    return Probe(headings=tuple(headings), tables=tuple(map(tuple, tables)),
                 paragraphs=tuple(paragraphs), figures=tuple(SourceFigure(src) for src in images))


def _plain_text(data: bytes) -> Probe:
    lines = decoded(data).splitlines()
    return Probe(paragraphs=tuple(t for line in lines for t in [collapse(line)] if t))


def _json(data: bytes) -> Probe:
    parsed = json.loads(decoded(data))
    formatted = json.dumps(parsed, indent=2, ensure_ascii=False)
    lines = formatted.splitlines()
    return Probe(paragraphs=tuple(t for line in lines for t in [collapse(line)] if t))


def _pdf(data: bytes) -> Probe:
    # pypdf logs a line for each small fault it reads past.
    log = logging.getLogger("pypdf")
    level = log.level
    log.setLevel(logging.ERROR)
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            reader.decrypt("")
        pages = len(reader.pages)
        try:
            lines = tuple(
                line for page in reader.pages for line in page.extract_text().split("\n"))
        except Exception:  # noqa: BLE001 - only the gutter cleanup needs the text layer
            lines = ()
        return Probe(pages=pages, lines=lines)
    finally:
        log.setLevel(level)


_PROBES = {"docx": _word, "pptx": _slides, "html": _html, "markdown": _markdown,
           "text": _plain_text, "json": _json, "pdf": _pdf}
FORMATS = frozenset(_PROBES)


def probe(data: bytes, fmt: str) -> Probe:
    try:
        return _PROBES[fmt](data)
    except PackageError as error:
        raise ProbeError(str(error)) from error
    except ProbeError:
        raise
    except Exception as error:
        raise ProbeError(f"the {fmt} source cannot be read: {type(error).__name__}: {error}"
                         [:300]) from error
