"""PowerPoint slides: shapes and text, connector ends, and the geometry of block arrows.

A slide is a diagram when it draws a connector or an arrow. A connector end that names a shape
(`a:stCxn`, `a:endCxn`) is exact. An end that names none is found by where it lies, and a block
arrow joins the box behind its tail to the box ahead of its head: those edges are `geometric`.
A free text close beside an arrow is the label of its edge. Every shape of a diagram slide gets
one element.
"""
from __future__ import annotations

import math
import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from xml.etree import ElementTree

from hive.ingest.diagram.check import check_shapes
from hive.ingest.diagram.geometry import Box, Point, at_point
from hive.ingest.diagram.model import (
    BOTH,
    EXACT,
    FORWARD,
    GEOMETRIC,
    UNDIRECTED,
    Drawing,
    Edge,
    Label,
    Node,
    Page,
    Picture,
)
from hive.ingest.ledger import GAP, LEFT_OUT
from hive.ingest.opc import Package, R, walk

_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_SLIDE_SIZE = (12192000, 6858000)
_INCH = 914400
# How far from a box the end of a line that names no shape may lie, and how far from its arrow
# a text may stand to be its label.
_END_TOLERANCE = _INCH // 4
_LABEL_GAP = _INCH // 2
_LINES = re.compile(r"line|(?:straight|bent|curved)Connector\d")
# {preset: (direction before rotation and flips, whether it has a head at both ends)}
_ARROWS = {
    "rightArrow": ((1, 0), False), "notchedRightArrow": ((1, 0), False),
    "stripedRightArrow": ((1, 0), False), "leftArrow": ((-1, 0), False),
    "upArrow": ((0, -1), False), "downArrow": ((0, 1), False),
    "leftRightArrow": ((1, 0), True), "upDownArrow": ((0, 1), True),
}
# Arrows whose two ends a straight line does not give.
_TURNING = frozenset({
    "bentArrow", "bentUpArrow", "uturnArrow", "curvedRightArrow", "curvedLeftArrow",
    "curvedUpArrow", "curvedDownArrow", "leftUpArrow", "leftRightUpArrow", "quadArrow",
    "circularArrow",
})
_SKIPPED_PLACEHOLDERS = frozenset({"sldNum", "dt", "ftr", "hdr"})
_TITLES = frozenset({"title", "ctrTitle"})


@dataclass
class _Shape:
    key: str
    tag: str
    lines: list[str]
    box: Box | None
    prst: str = ""
    textbox: bool = False
    placeholder: str = ""
    rotation: float = 0.0
    flip: tuple[bool, bool] = (False, False)
    alt: str = ""
    start: str | None = None
    end: str | None = None
    heads: tuple[bool, bool] = (False, False)
    picture: str | None = None
    graphic: str = ""

    @property
    def text(self) -> str:
        return " ".join(self.lines)

    @property
    def connector(self) -> bool:
        return self.tag == "cxnSp" or (self.tag == "sp" and bool(_LINES.fullmatch(self.prst)))

    @property
    def arrow(self) -> bool:
        return self.tag == "sp" and (self.prst in _ARROWS or self.prst in _TURNING)

    def turned(self, point: Point) -> Point:
        """A point of the shape's own frame, relative to its centre, as the slide shows it."""
        x = -point[0] if self.flip[0] else point[0]
        y = -point[1] if self.flip[1] else point[1]
        angle = math.radians(self.rotation)
        return (x * math.cos(angle) - y * math.sin(angle),
                x * math.sin(angle) + y * math.cos(angle))

    def point(self, offset: Point) -> Point:
        assert self.box is not None
        turned = self.turned(offset)
        return self.box.centre[0] + turned[0], self.box.centre[1] + turned[1]


# A transform from the coordinates of a group to those of the slide: (scale, shift) per axis.
_Frame = tuple[float, float, float, float]
_SLIDE: _Frame = (1.0, 0.0, 1.0, 0.0)


def _pair(element: ElementTree.Element | None, first: str, second: str) -> tuple[int, int] | None:
    if element is None:
        return None
    try:
        return int(element.get(first, "")), int(element.get(second, ""))
    except ValueError:
        return None


def _box(transform: ElementTree.Element | None, frame: _Frame) -> Box | None:
    if transform is None:
        return None
    offset = _pair(transform.find(f"{_A}off"), "x", "y")
    extent = _pair(transform.find(f"{_A}ext"), "cx", "cy")
    if offset is None or extent is None:
        return None
    sx, dx, sy, dy = frame
    return Box(offset[0] * sx + dx, offset[1] * sy + dy, extent[0] * sx, extent[1] * sy)


def _inner_frame(transform: ElementTree.Element | None, frame: _Frame) -> _Frame:
    outer = _box(transform, frame)
    if outer is None or transform is None:
        return frame
    offset = _pair(transform.find(f"{_A}chOff"), "x", "y")
    extent = _pair(transform.find(f"{_A}chExt"), "cx", "cy")
    if offset is None or extent is None or not extent[0] or not extent[1]:
        return frame
    sx, sy = outer.width / extent[0], outer.height / extent[1]
    return sx, outer.x - offset[0] * sx, sy, outer.y - offset[1] * sy


def _lines(element: ElementTree.Element) -> list[str]:
    body = element.find(f"{_P}txBody")
    if body is None:
        body = element.find(f"{_A}graphic/{_A}graphicData/{_A}tbl")
    if body is None:
        return []
    lines = []
    for paragraph in body.iter(f"{_A}p"):
        text = "".join((n.text or "") if n.tag == f"{_A}t" else " " if n.tag == f"{_A}br" else ""
                       for n in paragraph.iter())
        if " ".join(text.split()):
            lines.append(" ".join(text.split()))
    return lines


def _children(tree: ElementTree.Element) -> Iterator[ElementTree.Element]:
    """The shapes of a tree, with the modern form of what is written twice."""
    for child in tree:
        if child.tag == f"{_MC}AlternateContent":
            chosen = child.find(f"{_MC}Choice")
            if chosen is None:
                chosen = child.find(f"{_MC}Fallback")
            if chosen is not None:
                yield from _children(chosen)
        elif child.tag.rpartition("}")[2] not in ("nvGrpSpPr", "grpSpPr", "extLst"):
            yield child


def _head(line: ElementTree.Element | None, end: str) -> bool:
    found = None if line is None else line.find(f"{_A}{end}")
    return found is not None and found.get("type", "none") != "none"


def _shape(element: ElementTree.Element, frame: _Frame, relations: dict) -> _Shape | None:
    tag = element.tag.rpartition("}")[2]
    naming = next((n for n in element if n.tag.rpartition("}")[2].startswith("nv")), None)
    properties = None if naming is None else naming.find(f"{_P}cNvPr")
    if naming is None or properties is None:
        return _Shape("", tag, [], None) if tag == "contentPart" else None
    spread = element.find(f"{_P}grpSpPr" if tag == "grpSp" else f"{_P}spPr")
    transform = (element.find(f"{_P}xfrm") if tag == "graphicFrame"
                 else None if spread is None else spread.find(f"{_A}xfrm"))
    shape = _Shape(properties.get("id", ""), tag, _lines(element), _box(transform, frame),
                   alt=" ".join((properties.get("descr") or "").split()))
    if transform is not None:
        shape.rotation = int(transform.get("rot", "0") or 0) / 60000
        shape.flip = (transform.get("flipH") in ("1", "true"),
                      transform.get("flipV") in ("1", "true"))
    if spread is not None:
        preset = spread.find(f"{_A}prstGeom")
        shape.prst = "" if preset is None else preset.get("prst", "")
        line = spread.find(f"{_A}ln")
        shape.heads = _head(line, "headEnd"), _head(line, "tailEnd")
    placeholder = naming.find(f"{_P}nvPr/{_P}ph")
    if placeholder is not None:
        shape.placeholder = placeholder.get("type", "body")
    drawn = naming.find(f"{_P}cNvSpPr")
    shape.textbox = drawn is not None and drawn.get("txBox") in ("1", "true")
    for name, end in (("stCxn", "start"), ("endCxn", "end")):
        found = naming.find(f"{_P}cNvCxnSpPr/{_A}{name}")
        if found is not None:
            setattr(shape, end, found.get("id"))
    fill = element.find(f"{_P}blipFill") if tag == "pic" else (
        None if spread is None else spread.find(f"{_A}blipFill"))
    blip = None if fill is None else fill.find(f"{_A}blip")
    if blip is not None:
        shape.picture = relations.get(blip.get(f"{R}embed", ""), (None, None))[1]
    data = element.find(f"{_A}graphic/{_A}graphicData")
    if data is not None:
        shape.graphic = data.get("uri", "").rpartition("/")[2]
    return shape


def _shapes(tree: ElementTree.Element, frame: _Frame, relations: dict) -> Iterator[_Shape]:
    for element in _children(tree):
        shape = _shape(element, frame, relations)
        if shape is None:
            continue
        yield shape
        if shape.tag == "grpSp":
            spread = element.find(f"{_P}grpSpPr")
            transform = None if spread is None else spread.find(f"{_A}xfrm")
            yield from _shapes(element, _inner_frame(transform, frame), relations)


def _inherited(package: Package, part: str) -> dict[str, Box]:
    """The places of the placeholders of a slide's layout and master, by placeholder."""
    places: dict[str, Box] = {}
    for _ in range(2):
        relations = package.relations(part)
        above = next((target for kind, target in relations.values()
                      if kind in ("slideLayout", "slideMaster")), "")
        if above not in package.names:
            break
        part = above
        for shape in package.xml(part).iter(f"{_P}sp"):
            placeholder = shape.find(f"{_P}nvSpPr/{_P}nvPr/{_P}ph")
            box = _box(shape.find(f"{_P}spPr/{_A}xfrm"), _SLIDE)
            if placeholder is None or box is None:
                continue
            for key in (f"idx {placeholder.get('idx')}", placeholder.get("type", "body")):
                places.setdefault(key, box)
    return places


def _placed(package: Package, part: str, root: ElementTree.Element,
            shapes: Sequence[_Shape]) -> None:
    missing = {s.key for s in shapes if s.placeholder and s.box is None}
    if not missing:
        return
    places = _inherited(package, part)
    for element in root.iter(f"{_P}sp"):
        properties = element.find(f"{_P}nvSpPr/{_P}cNvPr")
        placeholder = element.find(f"{_P}nvSpPr/{_P}nvPr/{_P}ph")
        if properties is None or placeholder is None or properties.get("id") not in missing:
            continue
        box = places.get(f"idx {placeholder.get('idx')}") or places.get(
            placeholder.get("type", "body"))
        for shape in shapes:
            if shape.key == properties.get("id"):
                shape.box = box


def _along(shape: _Shape) -> tuple[Point, float, float]:
    """(direction of a straight arrow on the slide, half its length, half its breadth)."""
    assert shape.box is not None
    local = _ARROWS[shape.prst][0]
    length, breadth = ((shape.box.width, shape.box.height) if local[0]
                       else (shape.box.height, shape.box.width))
    return shape.turned(local), length / 2, breadth / 2


def _arrow_ends(shape: _Shape, boxes: dict[str, Box]) -> dict[str, str]:
    """{`tail` or `head`: the box that a straight block arrow joins at that end}."""
    assert shape.box is not None
    direction, half, breadth = _along(shape)
    centre = shape.box.centre
    reach = max(2 * half, _LABEL_GAP)
    found: dict[str, str] = {}
    for end, sign in (("tail", -1.0), ("head", 1.0)):
        point = (centre[0] + sign * half * direction[0], centre[1] + sign * half * direction[1])
        near = []
        for key, box in boxes.items():
            if box.distance(centre) == 0:
                # A box around the arrow is its background, not one of its ends.
                continue
            dx, dy = box.centre[0] - centre[0], box.centre[1] - centre[1]
            ahead = sign * (dx * direction[0] + dy * direction[1])
            aside = abs(dx * direction[1] - dy * direction[0])
            across = (abs(box.width * direction[1]) + abs(box.height * direction[0])) / 2
            distance = box.distance(point)
            if ahead > 0 and aside <= across + breadth and distance <= reach:
                near.append((distance, box.area, key))
        if near:
            found[end] = min(near)[2]
    return found


def _line_ends(shape: _Shape) -> tuple[Point, Point]:
    assert shape.box is not None
    half = shape.box.width / 2, shape.box.height / 2
    return shape.point((-half[0], -half[1])), shape.point((half[0], half[1]))


def _overlap(first: tuple[float, float], second: tuple[float, float]) -> float:
    shared = min(first[0] + first[1], second[0] + second[1]) - max(first[0], second[0])
    return shared / max(1.0, min(first[1], second[1]))


def _beside(edge_shape: _Shape, text: _Shape) -> float | None:
    """How far a free text stands from a line or an arrow that it can label, or None."""
    if edge_shape.box is None or text.box is None:
        return None
    arrow, box = edge_shape.box, text.box
    if edge_shape.connector:
        start, end = _line_ends(edge_shape)
        middle = (start[0] + end[0]) / 2, (start[1] + end[1]) / 2
        distance = box.distance(middle)
        return distance if distance <= _END_TOLERANCE else None
    direction = _along(edge_shape)[0]
    if abs(direction[0]) >= abs(direction[1]):
        shared = _overlap((arrow.x, arrow.width), (box.x, box.width))
    else:
        shared = _overlap((arrow.y, arrow.height), (box.y, box.height))
    gap = arrow.gap(box)
    return gap if gap <= _LABEL_GAP and shared >= 0.5 else None


def _title(shapes: Sequence[_Shape], used: set[str], size: tuple[int, int]) -> _Shape | None:
    titled = next((s for s in shapes if s.placeholder in _TITLES and s.lines), None)
    if titled is not None:
        return titled
    wide = [s for s in shapes
            if s.textbox and s.lines and s.key not in used and s.box is not None
            and s.box.y < size[1] / 5 and s.box.width >= size[0] * 0.4]
    return min(wide, key=lambda s: s.box.y) if wide else None  # type: ignore[union-attr]


_Refused = dict[str, tuple[str, str]]


def _edges(shapes: Sequence[_Shape], size: tuple[int, int]) -> tuple[dict[str, Edge], _Refused]:
    """({shape: the edge it draws}, {shape: (its state, why it draws none)})."""
    by_key = {s.key: s for s in shapes}
    drawing = {s.key for s in shapes if s.connector or s.arrow}
    solid = [s for s in shapes
             if s.box is not None and s.key not in drawing and s.tag in ("sp", "pic")
             and s.placeholder not in (_TITLES | _SKIPPED_PLACEHOLDERS)
             # A shape that covers half the slide is its background.
             and s.box.area < size[0] * size[1] / 2]
    anywhere = {s.key: s.box for s in solid if s.box is not None}
    bodies = {s.key: s.box for s in solid
              if s.box is not None and not s.textbox and (s.lines or s.picture)}
    # A drawing of arrows between free texts has those texts as its boxes.
    if len(bodies) < 2:
        bodies = anywhere
    edges: dict[str, Edge] = {}
    refused: _Refused = {}
    for shape in shapes:
        if shape.connector:
            ends: list[str] = []
            derivation, how = EXACT, ""
            for position, named in enumerate((shape.start, shape.end)):
                if named in by_key:
                    if named not in drawing:
                        ends.append(str(named))
                    continue
                if shape.box is not None:
                    found = at_point(_line_ends(shape)[position], anywhere, _END_TOLERANCE)
                    if found is not None:
                        ends.append(found)
                        derivation = GEOMETRIC
                        how = "an end of the connector names no shape; it lies at this one"
            if len(ends) != 2 or (derivation == GEOMETRIC and ends[0] == ends[1]):
                if shape.start is None and shape.end is None and not any(shape.heads):
                    refused[shape.key] = (LEFT_OUT, (
                        "a line with no arrow head and no end glued to a shape, which joins "
                        "no two boxes"))
                else:
                    refused[shape.key] = (GAP, (
                        "a connector with an end that no box lies at, or both ends at one box"))
                continue
            head, tail = shape.heads
            source, target = ends[::-1] if head and not tail else ends
            arrow = BOTH if head and tail else FORWARD if head or tail else UNDIRECTED
            edges[shape.key] = Edge(shape.key, source, target, derivation, arrow, how=how)
        elif shape.arrow:
            if shape.prst in _TURNING or shape.box is None:
                refused[shape.key] = (
                    GAP, "a bent or curved arrow, or one with no place: its ends are not derived")
                continue
            ends_at = _arrow_ends(shape, bodies)
            if len(ends_at) != 2 or ends_at["tail"] == ends_at["head"]:
                refused[shape.key] = (GAP, "a block arrow with no box at one end")
                continue
            edges[shape.key] = Edge(
                shape.key, ends_at["tail"], ends_at["head"], GEOMETRIC,
                BOTH if _ARROWS[shape.prst][1] else FORWARD,
                how="a block arrow between two boxes")
    return edges, refused


def _labels(shapes: Sequence[_Shape], edges: dict[str, Edge], nodes: set[str]) -> set[str]:
    """Give each edge its own text, else the closest free text beside it. Returns the keys of
    the texts that became labels."""
    by_key = {s.key: s for s in shapes}
    for key, edge in edges.items():
        own = by_key[key].lines
        if own:
            edge.label, edge.detail = own[0], own[1:]
    free = [s for s in shapes if s.textbox and s.lines and s.key not in nodes]
    pairs = sorted(
        (distance, number, text.key, key)
        for number, text in enumerate(free)
        for key, edge in edges.items() if not edge.label
        if (distance := _beside(by_key[key], text)) is not None)
    taken: set[str] = set()
    for _, _, text, key in pairs:
        if text in taken or edges[key].label:
            continue
        lines = by_key[text].lines
        edges[key].label, edges[key].detail, edges[key].label_key = lines[0], lines[1:], text
        taken.add(text)
    return taken


def _diagram(page: Page, shapes: Sequence[_Shape], size: tuple[int, int]) -> None:
    edges, refused = _edges(shapes, size)
    ends = {key for edge in edges.values() for key in (edge.source, edge.target)}
    nodes = {s.key for s in shapes
             if s.key in ends or (
                 s.tag == "sp" and s.lines and not (s.connector or s.arrow or s.textbox)
                 and s.placeholder not in (_TITLES | _SKIPPED_PLACEHOLDERS))}
    labels = _labels(shapes, edges, nodes)
    title = _title(shapes, ends | labels, size)
    if title is not None:
        page.title = title.text
    for shape in shapes:
        key, text = shape.key, shape.text
        if shape.picture:
            page.pictures.append(Picture(key, shape.picture, shape.alt))
        if key in edges:
            page.edges.append(edges[key])
            page.recorded(key, "edge", text)
        elif key in refused:
            state, reason = refused[key]
            kind = "connector" if shape.connector else "arrow"
            (page.gap if state == GAP else page.left_out)(key, kind, reason, text)
        elif key in nodes:
            page.nodes.append(Node(key, text or shape.alt))
            page.recorded(key, "node", text or shape.alt)
        elif key in labels:
            page.recorded(key, "edge label", text)
        elif title is not None and key == title.key:
            page.labels.append(Label(key, text, "title"))
            page.recorded(key, "title", text)
        elif shape.placeholder in _SKIPPED_PLACEHOLDERS:
            page.left_out(key, "placeholder", "a slide number, date or footer", text)
        elif shape.tag == "grpSp":
            page.recorded(key, "group")
        elif shape.picture:
            page.recorded(key, "picture", text)
        elif shape.tag == "graphicFrame":
            if shape.graphic == "table":
                page.left_out(key, "table", "a table: its cells are in the document record", text)
            else:
                page.gap(key, "graphic", f"a {shape.graphic or 'graphic'} frame, such as a "
                         "chart or SmartArt, which is not read")
        elif shape.tag == "contentPart":
            page.gap(key or "ink", "ink", "ink drawn on the slide, which is not read")
        elif text:
            page.labels.append(Label(key, text, "text"))
            page.recorded(key, "text", text)
        else:
            page.left_out(key, "shape", "a shape with no text that no connector or arrow joins")


def _written(element: ElementTree.Element) -> str:
    return "".join(n.text or "" for n in element.iter(f"{_A}t"))


def _check(page: Page, tree: ElementTree.Element) -> None:
    """Compare a diagram slide with the text that its shapes and tables hold."""
    bodies = (f"{_P}txBody", f"{_A}tbl")
    shapes = [_written(n) for n in walk(tree, frozenset({f"{_MC}Fallback"})) if n.tag in bodies]
    parts = [_written(n) for n in tree.iter() if n.tag in (*bodies, f"{_A}p")]
    parts += [n.get("descr", "") for n in tree.iter(f"{_P}cNvPr")]
    check_shapes(page, shapes, parts)


def slide_size(package: Package) -> tuple[int, int]:
    main = package.main_part("ppt/presentation.xml")
    found = _pair(package.xml(main).find(f"{_P}sldSz"), "cx", "cy")
    return found or _SLIDE_SIZE


def read_slides(data: bytes) -> Drawing:
    package = Package(data)
    size = slide_size(package)
    drawing = Drawing()
    for number, part in enumerate(package.slides(), 1):
        root = package.xml(part)
        tree = root.find(f"{_P}cSld/{_P}spTree")
        page = Page(number, f"Slide {number}")
        drawing.pages.append(page)
        if tree is None:
            page.gap("0", "slide", "the slide holds no shape tree")
            continue
        shapes = list(_shapes(tree, _SLIDE, package.relations(part)))
        _placed(package, part, root, shapes)
        if any(s.connector or s.arrow for s in shapes):
            _diagram(page, shapes, size)
            _check(page, tree)
            continue
        page.title = next((s.text for s in shapes if s.placeholder in _TITLES), "")
        page.pictures = [Picture(s.key, s.picture, s.alt) for s in shapes if s.picture]
        page.left_out("0", "slide", "no connector or arrow: not read as a diagram. Its text is "
                      "in the document record", " ".join(
                          t for n in walk(tree, frozenset({f"{_MC}Fallback"}))
                          if n.tag == f"{_A}t" for t in [n.text or ""]))
    return drawing
