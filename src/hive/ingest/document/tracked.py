"""Tracked changes of a Word file: marked for the reader, and written as CriticMarkup.

Docling reads a Word file as it looks with every change accepted. It drops a deletion with no
mark, and it loses text that was moved. So Docling is sent a copy of the file in which every
change is ordinary text, with the text of each one between two mark characters of its own.
Docling returns the marks where the text is, so it places each change itself. The record turns
them into CriticMarkup: `{++inserted++}` and `{--deleted--}`. A move is a deletion at the old
place and an insertion at the new one. Deleted text is never in a record outside its marks.

The mark characters are private use characters of the last Unicode plane. No model is involved.
"""
from __future__ import annotations

import io
import re
import zipfile
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from lxml import etree

from hive.ingest.document.probe import Probe, ProbeError, probe, word_styles
from hive.ingest.document.text import SYMBOL
from hive.ingest.ledger import RECORDED
from hive.ingest.opc import Package, PackageError

# The kind of a ledger element that is a change, and what the change did.
KIND = "tracked change"
INSERTED, DELETED, MOVED_FROM, MOVED_TO = "inserted", "deleted", "moved from", "moved to"
CHANGES = (INSERTED, DELETED, MOVED_FROM, MOVED_TO)
_REMOVALS = frozenset({DELETED, MOVED_FROM})

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
_WRAPPERS = {f"{_W}ins": INSERTED, f"{_W}del": DELETED, f"{_W}moveFrom": MOVED_FROM,
             f"{_W}moveTo": MOVED_TO}
_TEXTS = (f"{_W}t", f"{_W}delText", f"{_M}t")
_PARTS = frozenset({"header", "footer", "footnotes", "endnotes", "comments"})
_NOTES = ("footnote", "endnote")
# What a removed run may hold besides text. It becomes text of the deletion, or it goes.
_DRAWN = frozenset({f"{_W}drawing", f"{_W}pict", f"{_W}object", f"{_MC}AlternateContent"})
_SPELLED = {f"{_W}tab": " ", f"{_W}ptab": " ", f"{_W}br": " ", f"{_W}cr": " "}
_DROPPED = frozenset({f"{_W}footnoteReference", f"{_W}endnoteReference", f"{_W}fldChar",
                      f"{_W}instrText", f"{_W}delInstrText", f"{_W}softHyphen"})
# Characters that a run holds as elements. In changed content they are texts like any other.
_CHARACTERS = {f"{_W}noBreakHyphen": "-", f"{_W}sym": SYMBOL}

_FIRST = 0x100000
_LAST = 0x10FFFD
_LIMIT = (_LAST - _FIRST + 1) // 2
_MARK = re.compile(f"([{chr(_FIRST)}-{chr(_LAST)}])")


def written(kind: str, text: str) -> str:
    """A change in CriticMarkup. Text that would close the span early is escaped."""
    sign = "--" if kind in _REMOVALS else "++"
    return f"{{{sign}{text.replace(sign + '}', sign + chr(92) + '}')}{sign}}}"


def counts(elements: Sequence[Mapping[str, object]]) -> dict[str, int]:
    """How many changes of each sort a record holds."""
    found = Counter(str(e.get("change")) for e in elements
                    if e.get("kind") == KIND and e.get("state") == RECORDED)
    return {change: found[change] for change in CHANGES}


@dataclass
class Change:
    kind: str
    author: str | None
    date: str | None
    # The name that the two ends of a move share.
    move: str | None = None
    # The whole change as the source reads, and each of its texts, which a record must hold.
    text: str = ""
    pieces: list[str] = field(default_factory=list)
    equation: bool = False

    @property
    def removed(self) -> bool:
        return self.kind in _REMOVALS


@dataclass(frozen=True)
class Tracked:
    """The changes of one file, and how to read a text that carries their marks."""

    changes: tuple[Change, ...] = ()
    # The copy that the reader is sent, counted as a source is, and the paragraphs of its
    # comments: each change among the words around it, also one that the reader loses.
    source: Probe | None = None
    comments: tuple[str, ...] = ()

    def segments(self, text: str) -> list[tuple[int | None, str]]:
        """(number of the change or None, text). The runs of one change are one segment."""
        if not self.changes:
            return [(None, text)]
        parts = _MARK.split(text)
        active: int | None = None
        # A text that a reader cut inside a change starts with the end of it.
        if len(parts) > 1:
            number, closing = divmod(ord(parts[1]) - _FIRST, 2)
            active = number if closing else None
        found: list[tuple[int | None, str]] = []
        for at, part in enumerate(parts):
            if at % 2:
                number, closing = divmod(ord(part) - _FIRST, 2)
                active = None if closing else number
            elif not part:
                continue
            elif found and found[-1][0] == active:
                found[-1] = (active, found[-1][1] + part)
            elif (active is not None and len(found) > 1 and found[-2][0] == active
                    and not found[-1][1].strip()):
                between = found.pop()[1]
                found[-1] = (active, found[-1][1] + between + part)
            else:
                found.append((active, part))
        return found

    def verify(self, value: object) -> None:
        """Refuse an answer of the reader in which a text of a removal is cut apart: a part of
        it could then stand with no mark."""
        if isinstance(value, dict):
            value = list(value.values())
        if isinstance(value, list):
            for item in value:
                self.verify(item)
        if not isinstance(value, str) or not self.changes:
            return
        opened: int | None = None
        cut: list[int] = []
        for sign in _MARK.findall(value):
            number, closing = divmod(ord(sign) - _FIRST, 2)
            if closing:
                cut += [] if opened == number else [number]
                opened = None
            else:
                cut += [] if opened is None else [opened]
                opened = number
        cut += [] if opened is None else [opened]
        if any(self.changes[number].removed for number in cut):
            raise ValueError(
                "the reader cut deleted text apart, so a part of it could lose its mark")

    def accepted(self, text: str) -> str:
        """The text as it reads with every change accepted."""
        return "".join(part for number, part in self.segments(text)
                       if number is None or not self.changes[number].removed)

    def marked(self, text: str) -> str:
        """The text in CriticMarkup."""
        return "".join(part if number is None else written(self.changes[number].kind, part)
                       for number, part in self.segments(text))

    def shown(self, value: Any) -> Any:
        """`value` with every text in it in CriticMarkup."""
        if not self.changes:
            return value
        if isinstance(value, str):
            return self.marked(value)
        if isinstance(value, dict):
            return {key: self.shown(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.shown(item) for item in value]
        return value


@dataclass(frozen=True)
class Marked:
    # What the reader is sent: the file itself when it holds no change to mark.
    data: bytes
    tracked: Tracked


def _above(node: etree._Element) -> Iterator[etree._Element]:
    parent = node.getparent()
    while parent is not None:
        yield parent
        parent = parent.getparent()


def _wrappers(root: etree._Element) -> list[etree._Element]:
    """The elements that hold changed content, in document order. The empty ones that mark a
    changed paragraph mark or table row hold none."""
    return [e for e in root.iter(*_WRAPPERS)
            if len(e) and e.getparent().tag != f"{_M}ctrlPr"]


def _mark_removed(paragraph: etree._Element) -> bool:
    """Whether a change deleted or moved away the paragraph mark."""
    return any(_WRAPPERS.get(e.tag) in _REMOVALS
               for e in paragraph.iterfind(f"{_W}pPr/{_W}rPr/*"))


def _owner(node: etree._Element) -> etree._Element | None:
    """The change that a text belongs to. A removal counts before an insertion around it."""
    nearest: dict[str, etree._Element] = {}
    for parent in _above(node):
        if parent.tag in _WRAPPERS and len(parent):
            nearest.setdefault(_WRAPPERS[parent.tag], parent)
    return next((nearest[k] for k in (DELETED, MOVED_FROM, MOVED_TO, INSERTED) if k in nearest),
                None)


def _removal(node: etree._Element) -> etree._Element | None:
    owner = _owner(node)
    return owner if owner is not None and _WRAPPERS[owner.tag] in _REMOVALS else None


def _in_fallback(node: etree._Element, below: etree._Element | None = None) -> bool:
    """Whether the node is part of a copy for old readers, looking no higher than `below`."""
    for parent in _above(node):
        if parent is below:
            return False
        if parent.tag == f"{_MC}Fallback":
            return True
    return False


def _alternatives(node: etree._Element) -> tuple[etree._Element | None, bool]:
    """The `mc:AlternateContent` that a node is written in, and whether in its fallback."""
    fallback = False
    for parent in _above(node):
        if parent.tag == f"{_MC}AlternateContent":
            return parent, fallback
        fallback = fallback or parent.tag == f"{_MC}Fallback"
    return None, False


def _move_names(root: etree._Element) -> dict[etree._Element, str]:
    ranges: dict[str, dict[str, str]] = {MOVED_FROM: {}, MOVED_TO: {}}
    starts = {f"{_W}moveFromRangeStart": MOVED_FROM, f"{_W}moveToRangeStart": MOVED_TO}
    ends = {f"{_W}moveFromRangeEnd": MOVED_FROM, f"{_W}moveToRangeEnd": MOVED_TO}
    names: dict[etree._Element, str] = {}
    for element in root.iter(etree.Element):
        number = element.get(f"{_W}id", "")
        if element.tag in starts:
            ranges[starts[element.tag]][number] = element.get(f"{_W}name", "")
        elif element.tag in ends:
            ranges[ends[element.tag]].pop(number, None)
        else:
            open_ranges = ranges.get(_WRAPPERS.get(element.tag, ""))
            if open_ranges:
                names[element] = list(open_ranges.values())[-1]
    return names


def _dropped_notes(body: etree._Element) -> dict[tuple[str, str], etree._Element]:
    """{(kind, id): the removal} of the notes that only removed content refers to."""
    removed: dict[tuple[str, str], etree._Element] = {}
    kept: set[tuple[str, str]] = set()
    for kind in _NOTES:
        for reference in body.iter(f"{_W}{kind}Reference"):
            name = (kind, reference.get(f"{_W}id", ""))
            removal = _removal(reference)
            if removal is None:
                kept.add(name)
            else:
                removed.setdefault(name, removal)
    return {name: removal for name, removal in removed.items() if name not in kept}


def _note_texts(
    roots: Mapping[str, etree._Element], kinds: Mapping[str, str],
    dropped: Mapping[tuple[str, str], etree._Element],
) -> tuple[dict[etree._Element, list[etree._Element]], set[str]]:
    """({removal: the texts of the notes that go with it}, the parts that hold them)."""
    texts: dict[etree._Element, list[etree._Element]] = {}
    parts: set[str] = set()
    for (kind, number), removal in dropped.items():
        for name, root in roots.items():
            if kinds.get(name) != f"{kind}s":
                continue
            for note in root.findall(f"{_W}{kind}"):
                if note.get(f"{_W}id", "") == number:
                    _write_characters(note)
                    texts.setdefault(removal, []).extend(
                        n for n in note.iter(*_TEXTS) if _owner(n) is None)
                    parts.add(name)
    return texts, parts


def _new_text(text: str) -> etree._Element:
    element = etree.Element(f"{_W}t")
    element.set(_SPACE, "preserve")
    element.text = text
    return element


def _write_characters(element: etree._Element) -> None:
    """Write each character that is an element under `element` as a text."""
    for node in list(element.iter(*_CHARACTERS)):
        node.getparent().replace(node, _new_text(_CHARACTERS[node.tag]))


class _Marker:
    def __init__(self) -> None:
        self.changes: list[Change] = []
        self.numbers: dict[etree._Element, int] = {}
        # The changes in a modern form that a fallback copy may repeat.
        self._originals: dict[tuple[object, ...], list[int]] = {}

    def mark(self, root: etree._Element, wrappers: Sequence[etree._Element],
             notes: Mapping[etree._Element, list[etree._Element]]) -> None:
        """Number the changes of one part and put their marks around their texts.

        `notes` are the texts of other parts that a removal of this part takes with it.
        """
        for wrapper in wrappers:
            _write_characters(wrapper)
        owned: dict[etree._Element, list[etree._Element]] = {}
        for node in root.iter(*_TEXTS, *_SPELLED):
            # Outside a run, a `w:tab` is a tab stop of a paragraph and not a character.
            if node.tag in _SPELLED and node.getparent().tag != f"{_W}r":
                continue
            owner = _owner(node)
            if owner is not None:
                owned.setdefault(owner, []).append(node)
        for removal, texts in notes.items():
            if removal in wrappers:
                owned.setdefault(removal, []).extend(texts)
        names = _move_names(root)
        for wrapper in wrappers:
            nodes = owned.get(wrapper, [])
            if any((n.text or "").strip() for n in nodes if n.tag in _TEXTS):
                self._change(wrapper, nodes, names.get(wrapper))
            elif _WRAPPERS[wrapper.tag] in _REMOVALS:
                for node in nodes:
                    if node.tag in _TEXTS:
                        node.getparent().remove(node)

    def _change(self, wrapper: etree._Element, nodes: Sequence[etree._Element],
                move: str | None) -> None:
        shown = [n for n in nodes if not _in_fallback(n, wrapper)]
        texts = [n for n in nodes if n.tag in _TEXTS]
        pieces = [str(n.text) for n in shown if n.tag in _TEXTS and (n.text or "").strip()]
        text = "".join(_SPELLED.get(n.tag, n.text or "") for n in shown)
        who, when = wrapper.get(f"{_W}author"), wrapper.get(f"{_W}date")
        # Word gives the copy for old readers change ids of its own, so what it says matches it.
        alternatives, copy = _alternatives(wrapper)
        key = (alternatives, wrapper.tag, who, when, text)
        if copy and self._originals.get(key):
            number = self._originals[key].pop(0)
        else:
            number = len(self.changes)
            if number >= _LIMIT:
                raise ProbeError(f"the file holds more than {_LIMIT} tracked changes")
            self.changes.append(Change(_WRAPPERS[wrapper.tag], who, when, move, text, pieces))
            if alternatives is not None and not copy:
                self._originals.setdefault(key, []).append(number)
        self.numbers[wrapper] = number
        change = self.changes[number]
        for node in texts:
            if node.tag == f"{_M}t":
                # An equation is converted symbol by symbol, so it cannot carry marks.
                change.equation = True
                run = node.getparent()
                # An earlier text of the same run may have taken it out already.
                if change.removed and run.getparent() is not None:
                    run.getparent().remove(run)
            elif node.text:
                node.tag = f"{_W}t"
                node.set(_SPACE, "preserve")
                node.text = f"{chr(_FIRST + 2 * number)}{node.text}{chr(_FIRST + 2 * number + 1)}"

    def clean(self, root: etree._Element) -> None:
        """Make the removed runs hold nothing but text of their deletion."""
        runs = [(run, removal) for run in root.iter(f"{_W}r")
                for removal in [_removal(run)] if removal is not None]
        for run, removal in runs:
            number = self.numbers.get(removal)
            for child in list(run):
                if child.tag in _DRAWN:
                    # The text of a removed text box is text of the deletion.
                    texts = [t.text for t in child.iter(f"{_W}t")
                             if t.text and not _in_fallback(t, run)]
                    if texts:
                        run.replace(child, _new_text(" ".join(texts)))
                    else:
                        run.remove(child)
                elif child.tag in _SPELLED and number is not None:
                    run.replace(child, _new_text(
                        f"{chr(_FIRST + 2 * number)}{_SPELLED[child.tag]}"
                        f"{chr(_FIRST + 2 * number + 1)}"))
                elif child.tag in _SPELLED or child.tag in _DROPPED:
                    run.remove(child)
        for equation in list(root.iter(f"{_M}oMath")):
            if _removal(equation) is not None and not list(equation.iter(f"{_M}t")):
                equation.getparent().remove(equation)

    def plain_removed(self, root: etree._Element,
                      styles: Mapping[str, tuple[str, int | None]]) -> None:
        """What the accepted document does not have must not count there. A heading with nothing
        but removed text must not open a section or take a heading number, and a paragraph that
        was removed with its mark must not take a list number."""
        tracked = Tracked(tuple(self.changes))
        for paragraph in root.iter(f"{_W}p"):
            text = "".join(
                t.text or "" for t in paragraph.iter(f"{_W}t")
                if next(p for p in _above(t) if p.tag == f"{_W}p") is paragraph)
            properties = paragraph.find(f"{_W}pPr")
            if properties is None or tracked.accepted(text).strip():
                continue
            chosen = properties.find(f"{_W}pStyle")
            name, level = styles.get(chosen.get(f"{_W}val", "") if chosen is not None else "",
                                     ("", None))
            outline = properties.find(f"{_W}outlineLvl")
            if outline is not None:
                level = int(outline.get(f"{_W}val", "9"))
            if _MARK.search(text) and ((level is not None and level < 9) or name == "title"):
                for tag in ("pStyle", "numPr", "outlineLvl"):
                    for found in properties.findall(f"{_W}{tag}"):
                        properties.remove(found)
            if (_mark_removed(paragraph)
                    and next(paragraph.iter(*_DRAWN, *_CHARACTERS, f"{_M}t"), None) is None):
                for found in properties.findall(f"{_W}numPr"):
                    properties.remove(found)
                # Numbering id 0 also cancels the numbering of the paragraph style.
                numbering = etree.SubElement(properties, f"{_W}numPr")
                etree.SubElement(numbering, f"{_W}numId").set(f"{_W}val", "0")


def _unwrap(wrappers: Sequence[etree._Element]) -> None:
    # The innermost first.
    for wrapper in reversed(wrappers):
        parent = wrapper.getparent()
        at = parent.index(wrapper)
        for child in list(wrapper):
            parent.insert(at, child)
            at += 1
        parent.remove(wrapper)


def _rewritten(package: Package, parts: Mapping[str, bytes]) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as target:
        for name in dict.fromkeys(package.zip.namelist()):
            target.writestr(name, parts[name] if name in parts else package.read(name))
    return out.getvalue()


def _mark(data: bytes) -> Marked:
    package = Package(data)
    main = package.main_part("word/document.xml")
    relations = package.relations(main)
    names = dict.fromkeys(
        (main, *(target for kind, target in relations.values()
                 if kind in _PARTS and target in package.names)))
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=True)
    roots = {name: etree.fromstring(package.source(name), parser) for name in names}
    wrappers = {name: _wrappers(root) for name, root in roots.items()}
    unmarked = {name for name, root in roots.items()
                if any(map(_mark_removed, root.iter(f"{_W}p")))}
    changed = unmarked | {name for name, found in wrappers.items() if found}
    if not changed:
        return Marked(data, Tracked())
    for name, root in roots.items():
        if any(_MARK.search(n.text or "") for n in root.iter(*_TEXTS)):
            raise ProbeError(
                f"part {name} holds characters that are reserved for the marks of tracked changes")
    kinds = {target: kind for kind, target in relations.values()}
    notes, noted = _note_texts(roots, kinds, _dropped_notes(roots[main]))
    changed |= noted
    marker = _Marker()
    for name, root in roots.items():
        marker.mark(root, wrappers[name], notes)
    # Without any text to mark, a copy still brings back moved content, and keeps the reader
    # from showing a removed picture as one of the document or numbering a removed paragraph.
    found = [w for held in wrappers.values() for w in held]
    moved = any(w.tag == f"{_W}moveTo" for w in found)
    drawn = any(_WRAPPERS[w.tag] in _REMOVALS and next(w.iter(*_DRAWN), None) is not None
                for w in found)
    if not (marker.changes or moved or drawn or unmarked):
        return Marked(data, Tracked())
    styles = word_styles(package, main)
    parts: dict[str, bytes] = {}
    for name in changed:
        root = roots[name]
        marker.clean(root)
        marker.plain_removed(root, styles)
        _unwrap(wrappers[name])
        parts[name] = etree.tostring(root.getroottree(), xml_declaration=True, encoding="UTF-8",
                                     standalone=True)
    sent = _rewritten(package, parts)
    if not marker.changes:
        return Marked(sent, Tracked())
    comments = tuple(
        text for name, root in roots.items() if kinds.get(name) == "comments"
        for paragraph in root.iter(f"{_W}p")
        for text in ["".join(t.text or "" for t in paragraph.iter(f"{_W}t"))] if text)
    return Marked(sent, Tracked(tuple(marker.changes), probe(sent, "docx"), comments))


def mark(data: bytes) -> Marked:
    """The copy of a Word file that the reader is sent, and the changes that its marks name."""
    try:
        return _mark(data)
    except PackageError as error:
        raise ProbeError(str(error)) from error
    except ProbeError:
        raise
    except Exception as error:
        raise ProbeError(
            f"the tracked changes cannot be read: {type(error).__name__}: {error}"[:300]
        ) from error
