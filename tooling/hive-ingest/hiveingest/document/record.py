"""The document record: sections, tables, figures and text, from a DoclingDocument.

Every element gets an id as it is read, and ends in one of three states: `recorded`, `left
out` with a reason and the actor that decided, or `gap`. Page headers, page footers and header
pictures are on Docling's furniture layer. They are left out of the record and listed whole.
Docling puts Word footnotes and endnotes there too. They are body content, so each one is
recorded at the end of the section that refers to it, which the source file tells.

The tracked changes of a Word file are in the record as CriticMarkup (see `tracked`). Section
ids and column names come from the text with every change accepted. Each change is an element
too, with its author and date.

A secret value never reaches the record (`hiveingest.masking`). Each one is masked where its text
enters the record, and gets a `left out` entry of its own, with the place, the label and the
detector. This holds for every version of a text with tracked changes. The check against the source
and the search for each change read the text as the reader returned it.

Ids are `<document>@<version>#<anchor>`. A section anchor comes from the heading text, because
section numbers move between versions. A table row anchor is `t4.r9`: table 4 in reading
order, row 9 below the column row, which is `r0`.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import re
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple

from hiveapispec import mask

from hiveingest.document import render
from hiveingest.document.check import check
from hiveingest.document.pdf_clean import (
    clean_glyph_artifacts,
    strip_code_gutter,
    strip_code_gutter_lines,
)
from hiveingest.document.probe import Probe
from hiveingest.document.text import SYMBOL, collapse, found, slug, squash
from hiveingest.document.tracked import KIND, Change, Tracked, written
from hiveingest.images import Pixels, pixels
from hiveingest.ledger import FURNITURE, GAP, LEFT_OUT, MASKED, RECORDED, Entry, verify_elements
from hiveingest.masking import Masking

RENDERING = "rendering of a drawing that is read from the file"
_CONTENT = ("texts", "tables", "pictures", "key_value_items", "form_items")
_HEADINGS = ("section_header", "title")
# Anchors this module gives out itself.
_RESERVED = re.compile(r"(?:t|p|fig)\d+|(?:left|gap|copy|chg|mask)-\d+|front-matter")
# `1 Purpose`, `2.1 Scope`, `3. Flow`. A longer bare number is a year or a quantity.
_NUMBER = re.compile(r"((?:\d{1,3}\.)+\d{0,3}|\d{1,2}(?= ))\.? *(?=\D)")
_PART = r"(?:\d{1,3}|[A-Za-z]|[IVX]{2,}|[ivx]{2,})"
# What a reader writes before a title: nothing, or `2`, `2.1.`, `A.1`, `(iv)`.
_SHOWN_NUMBER = re.compile(rf"(?:[(\[]?{_PART}(?:[.-]{_PART})*[.)\]]*)?")


# The role of a block that is a paragraph of the table of contents of its source.
CONTENTS = "contents"


class Block(NamedTuple):
    """One block of the record text, and the element that it shows."""

    text: str
    listed: bool
    # The text before masking, for the search for each tracked change.
    source: str
    element: str
    # The text of the element itself, without its markdown.
    plain: str
    role: str | None = None


@dataclass
class Record:
    base: str
    sections: list[dict] = field(default_factory=list)
    tables: list[dict] = field(default_factory=list)
    rows: list[dict] = field(default_factory=list)
    figures: list[dict] = field(default_factory=list)
    elements: list[Entry] = field(default_factory=list)
    markdown: str = ""
    # {element, text, listed, plain, role} of each block of the text, in order.
    blocks: list[dict] = field(default_factory=list)
    # The DoclingDocument, with the secrets masked.
    document: dict = field(default_factory=dict)
    # {what: [accounted for, counted in the source]}
    checked: dict[str, list[int]] = field(default_factory=dict)
    # Places whose drawings cannot be told apart and whose figures of the reader all stay.
    mixed_places: int = 0


def _split_number(shown: str) -> tuple[str, str]:
    """(title, number written before it) of a heading."""
    number = _NUMBER.match(shown)
    if number:
        return shown[number.end():], number.group(1).rstrip(".")
    return shown, ""


def picture_content(picture: dict) -> bytes | None:
    image = picture.get("image")
    if not image:
        return None
    _, _, encoded = str(image.get("uri", "")).partition("base64,")
    try:
        content = base64.b64decode(encoded, validate=True)
    except binascii.Error:
        return None
    return content or None


def _classified(picture: dict) -> dict | None:
    """The likeliest class that Docling gives a picture, in either of the ways it writes it."""
    predictions = ((picture.get("meta") or {}).get("classification") or {}).get("predictions")
    for annotation in picture.get("annotations") or []:
        if not predictions and annotation.get("kind") == "classification":
            predictions = annotation.get("predicted_classes")
    if not predictions:
        return None
    best = max(predictions, key=lambda p: float(p.get("confidence") or 0))
    return {"name": str(best.get("class_name")),
            "confidence": round(float(best.get("confidence") or 0), 3)}


def _image(picture: dict, content: bytes | None) -> dict | None:
    if content is None:
        return None
    image = picture["image"]
    size = image.get("size") or {}
    return {"sha256": hashlib.sha256(content).hexdigest(), "width": int(size.get("width", 0)),
            "height": int(size.get("height", 0)), "mimetype": image.get("mimetype")}


class Builder:
    def __init__(self, document: dict, base: str, fmt: str, probe: Probe | None,
                 tracked: Tracked):
        self.document, self.fmt, self.probe = document, fmt, probe
        # The marks that the texts of the reader carry. `read`, `grids` and `blocks` keep them.
        self.tracked = tracked
        self.record = Record(base)
        self.masking = Masking(document, probe, tracked)
        # The values that an entry of the record already lists.
        self._listed: set[str] = set()
        self.blocks: list[Block] = []
        # {text without white space: paragraphs of the table of contents not matched yet}
        self._contents = Counter(squash(t) for t in (probe.contents_entries if probe else ()))
        # Before masking too, for the search for each tracked change: (row id, cells) of the
        # table rows, and (text, reason) of what is left out.
        self._rows: list[tuple[str, list[str]]] = []
        self._aside: list[tuple[str, str]] = []
        self._lists = 0
        self._comments = 0
        self.seen: set[str] = set()
        # What the reader returned, in reading order, for the check against the source.
        self.read: list[str] = []
        self.grids: list[list[list[str]]] = []
        self.grids_left_out: list[list[list[str]]] = []
        self.pages: set[int] = set()
        self.furniture_pictures = 0
        # For each figure: whether the reader gave an image of it, and what that shows.
        self.returned: list[tuple[bool, Pixels | None]] = []
        # {heading of the source: the section that the reader's heading opened}
        self.matched: dict[int, int] = {}
        # Footnotes and endnotes of a Word file that have no place in the record yet.
        self.notes: list[str] = []
        # The block that starts each section.
        self._starts: list[int] = []
        self._open: list[dict] = []
        self._walked = False
        self._slugs: set[str] = set()
        self._numbers: dict[str, int] = {}

    # -- elements -------------------------------------------------------------------------------

    def _anchor(self, prefix: str) -> str:
        self._numbers[prefix] = self._numbers.get(prefix, 0) + 1
        number = self._numbers[prefix]
        return f"{prefix}{number:02d}" if prefix == "fig" else f"{prefix}{number}"

    @property
    def section(self) -> str:
        return self._open[-1]["id"] if self._open else "front-matter"

    def element(self, anchor: str, kind: str, state: str, layer: str = "body",
                **more: object) -> Entry:
        entry: Entry = {"id": f"{self.record.base}#{anchor}", "kind": kind, "state": state}
        # Page furniture, and what is found after the walk, has no place in a section.
        if layer != "furniture" and not self._walked:
            entry["section"] = self.section
        entry.update({k: v for k, v in more.items() if v is not None})
        self.record.elements.append(entry)
        quoted = entry.get("text")
        if isinstance(quoted, str):
            entry["text"] = self.masked(quoted, str(entry["id"]), "text", quote=True)
        return entry

    # -- secrets --------------------------------------------------------------------------------

    def listed(self, text: str, location: str, where: str, spans: Sequence[mask.Span],
               section: object = None) -> None:
        """A `left out` entry for each secret of `text` that was masked at `location`."""
        for span in spans:
            self._listed.add(self.masking.value(text, span))
            self.element(self._anchor("mask-"), MASKED, LEFT_OUT, "furniture",
                         record=self.record.base, location=location, field=where,
                         label=span.label, detector=span.detector, section=section, actor="code",
                         reason=f"a secret value is masked: {span.detector}")

    def masked(self, text: str, location: str, where: str, quote: bool = False) -> str:
        """`text` as the record holds it, which stands in `where` of the element `location`."""
        spans = self.masking.spans(text, quote)
        self.listed(text, location, where, spans)
        return self.masking.apply(text, spans)

    def left_out(self, kind: str, reason: str, anchor: str = "left-", layer: str = "body",
                 unmasked: str | None = None, **more: object) -> Entry:
        """`unmasked` is the text before masking, where `text` is already masked."""
        self._aside.append((unmasked or str(more.get("text") or ""), reason))
        return self.element(self._anchor(anchor), kind, LEFT_OUT, layer, reason=reason,
                            actor="code", rule=FURNITURE if layer == "furniture" else None,
                            **more)

    def gap(self, kind: str, reason: str, layer: str = "body", **more: object) -> Entry:
        return self.element(self._anchor("gap-"), kind, GAP, layer, reason=reason, **more)

    # -- the tree -------------------------------------------------------------------------------

    def node(self, reference: dict) -> tuple[str, dict]:
        path = str(reference.get("$ref", ""))
        _, collection, number = (path.split("/") + ["", ""])[:3]
        return collection, self.document[collection][int(number)]

    def children(self, node: dict) -> Iterator[tuple[str, dict]]:
        return (self.node(r) for r in node.get("children", []))

    def captions(self, node: dict) -> list[str]:
        found = []
        for reference in node.get("captions", []):
            _, caption = self.node(reference)
            found.append(caption.get("text", ""))
        return found

    def _mark(self, node: dict) -> None:
        self.seen.add(node["self_ref"])
        for page in node.get("prov", []):
            self.pages.add(int(page["page_no"]))

    def visit(self, collection: str, node: dict, inherited: str = "body", where: str = "") -> None:
        if node["self_ref"] in self.seen:
            return
        self._mark(node)
        own = node.get("content_layer", "body")
        layer = "furniture" if inherited == "furniture" else own
        if collection == "groups":
            self._group(node, layer, where)
            return
        if collection == "pictures":
            self._picture(node, layer, where)
            return
        if collection == "tables":
            self._table(node, layer, where)
            return
        label = str(node.get("label", collection))
        text = str(node.get("text", "")) or self._formatted(node)
        self.read.append(text)
        if collection != "texts":
            self.gap(label.replace("_", " "),
                     "the reader returned an item of a kind that the record cannot hold",
                     layer=layer, text=text or None)
        elif self._is_note(node, layer):
            self.notes.append(text)
        elif layer in ("furniture", "invisible", "background"):
            self.left_out(label.replace("_", " "), self._layer_reason(layer, where),
                          layer=layer, text=text)
        elif label in _HEADINGS and layer == "body":
            self._heading(node, text)
        else:
            self._paragraph(node, label, text, layer)
        for child in self.children(node):
            self.visit(*child, layer, where)

    @staticmethod
    def _layer_reason(layer: str, where: str) -> str:
        if layer == "invisible":
            return "hidden in the source (Docling invisible layer)"
        return f"Docling {layer} layer" + (f" ({where})" if where else "")

    def _group(self, node: dict, layer: str, where: str) -> None:
        name = str(node.get("name", ""))
        if layer == "furniture" and name not in ("", "group", "list"):
            # The outermost group says whether this is a header or a footer.
            where = f"{where}, {name}" if where and name == "textbox" else where or name
        label = node.get("label")
        if label == "inline":
            runs = [child for _, child in self.children(node)]
            if runs and all(self._is_note(run, layer) for run in runs):
                # One note with a link in it, which the reader cut into runs.
                for run in runs:
                    self._mark(run)
                text = "".join(str(run.get("text", "")) for run in runs)
                self.read.append(text)
                self.notes.append(text)
                return
        slide = re.fullmatch(r"slide-(\d+)", name)
        if self.fmt == "pptx" and label == "chapter" and slide:
            self._slide(node, int(slide.group(1)) + 1)
        if label == "inline" and layer != "furniture":
            self._inline(node, layer, where)
            return
        self._lists += label == "list"
        self._comments += label == "comment_section"
        for child in self.children(node):
            self.visit(*child, layer, where)
        self._lists -= label == "list"
        self._comments -= label == "comment_section"

    def _is_note(self, node: dict, layer: str) -> bool:
        """A footnote or an endnote of a Word file: Docling gives both the one label."""
        return self.fmt == "docx" and layer == "furniture" and node.get("label") == "footnote"

    def _formatted(self, node: dict) -> str:
        """The text of an item that is empty because it is written in several formats."""
        for collection, group in self.children(node):
            if collection == "groups" and group.get("label") == "inline":
                runs = [child for kind, child in self.children(group)
                        if kind == "texts" and not child.get("children")]
                if len(runs) == len(group.get("children", [])):
                    self._mark(group)
                    for run in runs:
                        self._mark(run)
                    return "".join(str(run.get("text", "")) for run in runs)
        return ""

    def _inline(self, node: dict, layer: str, where: str) -> None:
        """One paragraph that the reader cut where the formatting changes."""
        pieces: list[str] = []
        others: list[tuple[str, dict]] = []
        for collection, child in self.children(node):
            if collection != "texts" or child.get("label") in _HEADINGS:
                others.append((collection, child))
                continue
            self._mark(child)
            pieces.append(str(child.get("text", "")))
            others.extend(self.children(child))
        if pieces:
            # The runs carry their own spaces.
            text = "".join(pieces)
            self.read.append(text)
            if layer in ("invisible", "background"):
                self.left_out("text", self._layer_reason(layer, where), text=text)
            else:
                self._paragraph(node, "text", text, layer)
        for other in others:
            self.visit(*other, layer, where)

    def _paragraph(self, node: dict, label: str, text: str, layer: str) -> None:
        kind = label.replace("_", " ")
        if layer == "notes":
            # The layer also holds review comments, and only a slide has speaker notes.
            kind = "speaker note" if self.fmt == "pptx" and not self._comments else "comment"
        entry = self.element(self._anchor("p"), kind, RECORDED)
        if not text.strip():
            return
        if self.fmt == "pdf" and layer == "body" and label in ("code", "text"):
            cleaned = strip_code_gutter(text, is_code_block=(label == "code"))
            glyph_cleaned = clean_glyph_artifacts(cleaned)
            # Keep standalone `/g0` paragraphs for the bloat pass so the ledger audits their removal.
            text = glyph_cleaned if glyph_cleaned.strip() else cleaned
        def shown(held: str) -> str:
            if layer == "notes":
                return render.note(kind, held)
            if label == "list_item":
                return render.item(held, node.get("marker"), self._lists)
            return render.paragraph(label, held)

        masked = self.masked(text, str(entry["id"]), "text")
        key = squash(self.tracked.accepted(text))
        role = CONTENTS if self._contents[key] > 0 else None
        if role:
            self._contents[key] -= 1
        self._block(shown(masked), shown(text), entry, masked,
                    listed=layer != "notes" and label == "list_item", role=role)

    def _block(self, text: str, source: str, element: Entry, plain: str, listed: bool = False,
               role: str | None = None) -> None:
        self.blocks.append(Block(text, listed, source, str(element["id"]), plain, role))

    # -- sections -------------------------------------------------------------------------------

    def _title(self, text: str) -> tuple[str, str] | None:
        """(title, number shown) of a heading, or None for a title of the table of contents."""
        shown = collapse(text)
        if self.probe is not None and self.probe.headings is not None:
            # The source says what the title is; what the reader put before it is the number.
            for at, heading in enumerate(self.probe.headings):
                if at in self.matched:
                    continue
                parts = heading.title.split(SYMBOL)
                # A symbol of the title may be written as up to two characters, or not at all.
                title = re.search(
                    r"\s*\S{0,2}\s*".join(re.escape(part.strip()) for part in parts) + "$",
                    shown)
                if title is None:
                    continue
                before = shown[: title.start()].strip()
                if _SHOWN_NUMBER.fullmatch(before):
                    self.matched[at] = len(self.record.sections)
                    if before:
                        return title.group(), before.rstrip(".")
                    # The number is typed into the title itself.
                    return _split_number(title.group())
            if shown in self.probe.contents_titles:
                return None
        return _split_number(shown)

    def _heading(self, node: dict, text: str) -> None:
        accepted = self.tracked.accepted(text)
        # A heading that a change removed whole is only text of the record.
        found = self._title(accepted) if accepted.strip() or accepted == text else None
        if found is None:
            self._paragraph(node, "text", text, "body")
            return
        level = 0 if node.get("label") == "title" else int(node.get("level") or 1)
        self._section(found[0], found[1], level, collapse(text) if accepted != text else None)

    def _accepted_title(self, title: str, marked: str, spans: Sequence[mask.Span]) -> str:
        """The title of a heading with changes, without the secrets of any of its versions.
        `title` ends the heading as it reads with every change accepted."""
        before = collapse(self.tracked.accepted(marked)).removesuffix(title)
        masked = collapse(self.tracked.accepted(self.masking.apply(marked, spans)))
        return masked.removeprefix(before) if masked.startswith(before) else mask.MASK

    def _section(self, title: str, number: str, level: int, marked: str | None = None) -> None:
        """Open a section. `marked` is the whole heading as shown, when it holds a change."""
        while self._open and self._open[-1]["level"] >= level:
            self._open.pop()
        parent = self._open[-1]["id"] if self._open else None
        raw, held = title, marked or title
        spans = self.masking.spans(held)
        # Before the id is made from it.
        title = (self.masking.apply(title, spans) if marked is None
                 else self.masking.text(self._accepted_title(title, marked, spans)))
        name = slug(title)
        if _RESERVED.fullmatch(name):
            name = f"s-{name}"
        if name in self._slugs and parent:
            name = f"{parent}.{name}"
        stem, copy = name, 2
        while name in self._slugs:
            name, copy = f"{stem}-{copy}", copy + 1
        self._slugs.add(name)
        section = {"id": name, "cite": f"{self.record.base}#{name}", "number": number,
                   "title": title, "level": level, "parent": parent}
        self._open.append(section)
        self.record.sections.append(section)
        entry = self.element(name, "section", RECORDED)
        self.listed(held, f"{self.record.base}#{name}", "title", spans)
        self._starts.append(len(self.blocks))
        if marked is None:
            self._block(render.heading(level, number, title, name),
                        render.heading(level, number, raw, name), entry, title)
        else:
            masked = self.masking.apply(marked, spans)
            self._block(render.heading(level, "", masked, name),
                        render.heading(level, "", marked, name), entry, masked)

    def _slide(self, group: dict, number: int) -> None:
        """A slide is a section, named by its title when it has one."""
        title = ""
        for collection, child in self.children(group):
            if collection == "texts" and child.get("label") == "title":
                self._mark(child)
                title = collapse(str(child.get("text", "")))
                self.read.append(title)
                break
        self._open.clear()
        self._section(*_split_number(title or f"Slide {number}"), 1)
        self.record.sections[-1]["slide"] = number

    # -- footnotes and endnotes -----------------------------------------------------------------

    def _span(self, position: int) -> tuple[int, int]:
        """The blocks of a section without its subsections. Position -1 is the front matter."""
        bounds = [0, *self._starts, len(self.blocks)]
        return bounds[position + 1], bounds[position + 2]

    def heading_before(self, after: int) -> int:
        """The position of the last matched heading among the first `after` of the source, or
        -1 when there is none."""
        return max((p for at, p in self.matched.items() if at < after), default=-1)

    def heading_at(self, position: int) -> int:
        """The position of the last matched heading at or before a section, or -1."""
        return max((p for p in self.matched.values() if p <= position), default=-1)

    def referring_section(self, after: int, citing: str) -> int:
        """The position of the section that refers to a note after `after` source headings.

        The reader may open sections that the source does not count as headings, such as a Word
        title. The paragraph that holds the reference picks among them.
        """
        citing = squash(citing)
        first = self.heading_before(after)
        end = min((p for at, p in self.matched.items() if at >= after),
                  default=len(self.record.sections))
        for position in range(first, end):
            start, stop = self._span(position)
            text = self.tracked.accepted(" ".join(b.source for b in self.blocks[start:stop]))
            if citing and found(citing, squash(text)):
                return position
        return first

    def _insert(self, position: int | None, block: Block) -> str | None:
        """Add a block at the end of a section, or of the text. Returns the section id."""
        if position is None:
            self.blocks.append(block)
            return None
        section = self.record.sections[position]["id"] if position >= 0 else "front-matter"
        at = self._span(position)[1]
        self._starts[position + 1:] = [start + 1 for start in self._starts[position + 1:]]
        self.blocks.insert(at, block)
        return str(section)

    def place_note(self, kind: str, text: str, position: int | None) -> None:
        """Record a note at the end of a section, or of the text if its section is not known."""
        shown = kind if position is not None else f"{kind}, section not known"
        name = self._anchor("p")
        spans = self.masking.spans(text)
        masked = self.masking.apply(text, spans)
        section = self._insert(position, Block(
            render.note(shown, masked), False, render.note(shown, text),
            f"{self.record.base}#{name}", masked))
        entry = self.element(name, kind, RECORDED, section=section)
        self.listed(text, str(entry["id"]), "text", spans, section)

    # -- tables and pictures --------------------------------------------------------------------

    def _inside(self, node: dict, layer: str, where: str) -> list[str]:
        """Walk what a table or a picture holds: tables and pictures are elements of their own.

        Returns the other texts, which belong to the holder.
        """
        texts: list[str] = []
        pending = list(self.children(node))
        while pending:
            collection, child = pending.pop(0)
            if collection in ("tables", "pictures"):
                self.visit(collection, child, layer, where)
                continue
            if child["self_ref"] not in self.seen:
                self._mark(child)
                if collection == "texts":
                    texts.append(str(child.get("text", "")))
                pending[:0] = self.children(child)
        return texts

    def _table(self, node: dict, layer: str, where: str) -> None:
        grid = [[str(cell.get("text", "")) for cell in row]
                for row in (node.get("data") or {}).get("grid", [])]
        captions = self.captions(node)
        self.read.extend(captions)
        (self.grids if layer == "body" else self.grids_left_out).append(grid)
        if layer in ("furniture", "invisible", "background"):
            held, marks = self.masking.grid(grid)
            entry = self.left_out("table", self._layer_reason(layer, where), layer=layer,
                                  unmasked="\n".join(" | ".join(row) for row in grid),
                                  text="\n".join(" | ".join(row) for row in held))
            for row, column, spans in marks:
                self.listed(grid[row][column], str(entry["id"]),
                            f"row {row + 1} column {column + 1}", spans)
            self.read.extend(cell for row in grid for cell in row)
        elif not grid:
            self.gap("table", "the reader returned a table with no cells")
        else:
            self._record_table(grid, " ".join(captions))
        self._inside(node, layer, where)

    def _record_table(self, source: list[list[str]], caption: str) -> None:
        name = self._anchor("t")
        grid, marks = self.masking.grid(source)
        columns = [self.tracked.accepted(column) for column in grid[0]]
        keys: list[str] = []
        for at, column in enumerate(columns, 1):
            stem = collapse(column) or f"column {at}"
            key, copy = stem, 2
            while key in keys:
                key, copy = f"{stem} ({copy})", copy + 1
            keys.append(key)
        table = self.element(name, "table", RECORDED)
        self.element(f"{name}.r0", "column row", RECORDED)
        for number, cells in enumerate(grid[1:], 1):
            row = self.element(f"{name}.r{number}", "table row", RECORDED)
            self.record.rows.append({
                "id": row["id"], "table": name, "row": number, "section": self.section,
                "fields": dict(zip(keys, cells, strict=False)), "cells": cells})
            self._rows.append((str(row["id"]), source[number]))
        for at_row, at_column, spans in marks:
            self.listed(source[at_row][at_column], f"{self.record.base}#{name}.r{at_row}",
                        f"column {at_column + 1}", spans)
        raw = caption
        caption = self.masked(caption, f"{self.record.base}#{name}", "caption")
        self.record.tables.append({
            "id": name, "cite": f"{self.record.base}#{name}", "section": self.section,
            "rows": len(grid) - 1, "columns": columns, "caption": caption or None})
        self._block(render.table(name, grid, caption), render.table(name, source, raw), table,
                    caption)
        self.read.extend(cell for row in source for cell in row)

    def _picture(self, node: dict, layer: str, where: str) -> None:
        content = picture_content(node)
        image = _image(node, content)
        captions = self.captions(node)
        self.read.extend(captions)
        digest = image and image["sha256"]
        if layer == "furniture":
            self.furniture_pictures += 1
            self.left_out("picture", self._layer_reason(layer, where), layer=layer,
                          sha256=digest)
            for child in self.children(node):
                self.visit(*child, layer, where)
            return
        name = self._anchor("fig")
        for reference in node.get("captions", []):
            self._mark(self.node(reference)[1])
        labels = self._inside(node, layer, where)
        self.read.extend(labels)
        if layer == "invisible":
            reason = ("the reader put this picture on its invisible layer: it renders blank "
                      "or is hidden, and its content is not read")
        elif image is None:
            reason = "the reader returned no image for this picture: its content is not read"
        else:
            reason = "the picture is kept, its content is not read yet"
        entry = self.element(name, "figure", GAP, reason=reason, sha256=digest)
        place = f"{self.record.base}#{name}"
        raw = render.figure(name, " ".join(captions) or None, labels)
        captions = [self.masked(c, place, "caption") for c in captions]
        labels = [self.masked(t, place, "text in the picture") for t in labels]
        figure = {"id": name, "cite": place, "section": self.section,
                  "state": GAP, "reason": reason, "image": image,
                  "caption": " ".join(captions) or None, "text": labels}
        if classified := _classified(node):
            figure["class"] = classified
        self.record.figures.append(figure)
        self.returned.append((content is not None, pixels(content) if content else None))
        self._block(render.figure(name, figure["caption"], labels), raw, entry,
                    " ".join(captions))

    def recovered_figure(self, source: dict, position: int | None, why: str) -> None:
        """A figure that code found in the source and gives no figure of the reader: at the
        end of its section, or of the text when its section is not known."""
        name = self._anchor("fig")
        reason = f"{why}. Its content is not read yet"
        mark = render.figure(name, None, [])
        section = self._insert(position, Block(mark, False, mark, f"{self.record.base}#{name}", ""))
        self.element(name, "figure", GAP, reason=reason, sha256=source["sha256"],
                     source=source["part"], section=section)
        self.record.figures.append({
            "id": name, "cite": f"{self.record.base}#{name}", "section": section, "state": GAP,
            "reason": reason, "image": None, "caption": None, "text": [], "source": source,
            "recovered": True})

    def rendering_left_out(self, figure: dict) -> None:
        """Leave out a figure of the reader that only renders a drawing which is read from
        the file. Its caption and its texts stay in the record text."""
        element = f"{self.record.base}#{figure['id']}"
        at, block = next((n, b) for n, b in enumerate(self.blocks) if b.element == element)
        self.blocks[at] = block._replace(text=block.text.partition("\n")[2],
                                         source=block.source.partition("\n")[2])
        entry = next(e for e in self.record.elements if e["id"] == element)
        entry.update(state=LEFT_OUT, reason=RENDERING, actor="code")
        self.record.figures.remove(figure)

    # -- tracked changes ------------------------------------------------------------------------

    def _changes(self, end: int) -> None:
        """An element for each tracked change, saying where in the record it is.

        The blocks from `end` on are notes whose section is not known.
        """
        body: dict[int, list[str]] = {}
        aside: dict[int, list[str]] = {}
        places: dict[int, str] = {}
        rows: dict[int, str] = {}
        reasons: dict[int, str] = {}
        sections = [(self.record.sections[at]["id"] if at >= 0 else "front-matter",
                     *self._span(at)) for at in range(-1, len(self.record.sections))]
        sections.append(("", end, len(self.blocks)))
        for section, start, stop in sections:
            for block in self.blocks[start:stop if not section else min(stop, end)]:
                for number, part in self.tracked.segments(block.source):
                    if number is not None:
                        body.setdefault(number, []).append(part.replace("\\|", "|"))
                        places.setdefault(number, section)
        for row_id, cells in self._rows:
            for cell in cells:
                for number, part in self.tracked.segments(cell):
                    if number is not None:
                        body.setdefault(number, []).append(part)
                        rows.setdefault(number, row_id)
        for text, why in self._aside:
            for number, part in self.tracked.segments(text):
                if number is not None:
                    aside.setdefault(number, []).append(part)
                    reasons.setdefault(number, why)
        lost: list[Change] = []
        for number, change in enumerate(self.tracked.changes):
            state, reason, actor = RECORDED, None, None
            if change.equation:
                state = GAP
                reason = "part of this change is in an equation, which cannot carry its mark"
            elif _holds(body.get(number, []), change):
                pass
            elif _holds(body.get(number, []) + aside.get(number, []), change):
                state, actor = LEFT_OUT, "code"
                reason = f"the change is in text that is left out: {reasons[number]}"
            else:
                state = GAP
                reason = "this change is not in what the reader returned"
                lost += [change] if change.removed else []
            entry = self.element(
                f"chg-{number + 1}", KIND, state, section=places.get(number) or None,
                change=change.kind, author=change.author, date=change.date, move=change.move,
                row=rows.get(number), reason=reason, actor=actor)
            spans = self.masking.change_spans(number, change.text)
            entry["text"] = written(change.kind, mask.apply(change.text, spans))
            self.listed(change.text, str(entry["id"]), "text", spans, places.get(number) or None)
        if lost:
            self._unmarked(lost)

    def _unmarked(self, lost: Sequence[Change]) -> None:
        """Refuse a record in which removed text could stand as if it were still in the file."""
        if self.probe is None:
            return
        read = "\x00".join(squash(self.tracked.accepted(text)) for text in self.read)
        source = "\x00".join(map(squash, (
            *(self.probe.paragraphs or ()), *self.probe.placeholders,
            *(text for _, text in self.probe.margins),
            *(note.text for note in self.probe.notes or ()))))
        for piece in (squash(p) for change in lost for p in change.pieces):
            if piece and piece in read and piece not in source:
                raise ValueError("the reader returned deleted text without its mark")

    # -- the whole ------------------------------------------------------------------------------

    def build(self, errors: Sequence[str] = ()) -> Record:
        self.tracked.verify(self.document)
        for root in ("body", "furniture"):
            node = self.document[root]
            for child in self.children(node):
                self.visit(*child, root)
        self._walked = True
        for collection in _CONTENT:
            for node in self.document.get(collection, []):
                if node["self_ref"] not in self.seen:
                    self.gap(str(node.get("label", collection)).replace("_", " "),
                             "the reader returned this item outside the document tree",
                             text=node.get("text") or None)
        if not any(e["state"] == RECORDED or e["kind"] == "figure" for e in self.record.elements):
            self.gap("document", "the reader returned no body content")
        if errors:
            self.gap("document", "the reader reported a partial success", text="; ".join(errors))
        if self.probe is not None:
            check(self, self.probe)
        # No note of the source matches these, so nothing says what refers to them.
        end = len(self.blocks)
        for text in self.notes:
            self.place_note("footnote", text, None)
        if self.tracked.changes:
            self._changes(end)
        if self.fmt == "pdf":
            self._clean_pdf_consecutive_gutter_blocks()
        self.record.document, found = self.masking.document(self.document)
        for pointer, value, span in found:
            # A value that the record does not show, such as the original form of a text.
            if value not in self._listed:
                self.listed(value, f"docling.json/{pointer}", "value",
                            [mask.Span(0, len(value), span.label, span.detector)])
        verify_elements(self.record.elements)
        record, shown = self.record, self.tracked.shown
        record.markdown = shown(render.document([(b.text, b.listed) for b in self.blocks]))
        record.blocks = shown([{"element": b.element, "text": b.text, "listed": b.listed,
                                "plain": b.plain, **({"role": b.role} if b.role else {})}
                               for b in self.blocks])
        record.tables = shown(record.tables)
        record.rows, record.figures = shown(record.rows), shown(record.figures)
        record.elements, record.document = shown(record.elements), shown(record.document)
        return record


    def _clean_pdf_consecutive_gutter_blocks(self) -> None:
        """Strip gutter line numbers when Docling splits a PDF code block into one-line blocks."""
        by_id = {str(entry["id"]): entry for entry in self.record.elements}

        def _eligible(block: Block) -> tuple[str, str] | None:
            if block.listed or block.role is not None or "\n" in block.plain:
                return None
            entry = by_id.get(block.element)
            if entry is None or entry.get("state") != RECORDED:
                return None
            kind = str(entry.get("kind", ""))
            if kind not in ("text", "code"):
                return None
            return kind, str(entry.get("section", ""))

        idx = 0
        total = len(self.blocks)
        while idx < total:
            meta = _eligible(self.blocks[idx])
            if meta is None:
                idx += 1
                continue
            section = meta[1]
            end = idx + 1
            while end < total:
                nxt = _eligible(self.blocks[end])
                if nxt is None or nxt[1] != section:
                    break
                end += 1
            if end - idx >= 3:
                run = self.blocks[idx:end]
                kinds = [str(by_id[b.element]["kind"]) for b in run]
                plains = [b.plain for b in run]
                is_code = all(k == "code" for k in kinds)
                cleaned = strip_code_gutter_lines(plains, is_code_block=is_code)
                if cleaned != plains:
                    for offset, (block, kind, new_plain) in enumerate(
                        zip(run, kinds, cleaned, strict=True)
                    ):
                        if new_plain == block.plain:
                            continue
                        new_rendered = render.paragraph(kind, new_plain)
                        self.blocks[idx + offset] = block._replace(
                            text=new_rendered,
                            source=new_rendered if block.source == block.text else block.source,
                            plain=new_plain,
                        )
            idx = end


def _holds(parts: Sequence[str], change: Change) -> bool:
    """Whether these parts of the record, marked as this change, hold all of its text."""
    held = squash("".join(parts))
    return all(squash(piece) in held for piece in change.pieces)


def build(document: dict, base: str, fmt: str, probe: Probe | None,
          errors: Sequence[str] = (), tracked: Tracked | None = None) -> Record:
    """The record of one converted file. `base` is `<document id>@<version>`.

    `errors` are what the reader reported beside a partial success. `tracked` are the changes
    that the file the reader was sent carries marks of.
    """
    return Builder(document, base, fmt, probe, tracked or Tracked()).build(errors)
