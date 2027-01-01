"""Visio drawings (VSDX): shapes and text from the page XML, edges from the Connect elements.

A shape inherits the cells and the text that it does not set from its master. A connector is a
line shape that a Connect element glues to another shape, from its begin end or its end end. An
end that is not glued is found by where it lies, and that edge is `geometric`.
"""
from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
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
from hive.ingest.opc import Package, R

_V = "{http://schemas.microsoft.com/office/visio/2012/main}"
_ENDS = ("Begin", "End")
# How far from a box, in page units (inches), an end that is not glued may lie.
_TOLERANCE = 0.15
_CONTAINERS = ("Container", "List")
# The shape that holds the title of a container, such as the name of a lane.
_HEADING = "Heading"


@dataclass
class _Shape:
    key: str
    parent: _Shape | None
    kind: str
    cells: dict[str, str]
    text: str
    master: str
    structure: str
    picture: str | None = None
    children: list[_Shape] = field(default_factory=list)

    def number(self, name: str) -> float | None:
        try:
            return float(self.cells[name])
        except (KeyError, ValueError):
            return None

    @property
    def line(self) -> bool:
        return "BeginX" in self.cells and "EndX" in self.cells

    @property
    def container(self) -> bool:
        return self.structure in _CONTAINERS

    @property
    def heading(self) -> bool:
        return self.structure == _HEADING

    def box(self) -> Box | None:
        """Where a shape of the page itself lies. A part of a group has its group's coordinates."""
        if self.parent is not None:
            return None
        pin_x, pin_y = self.number("PinX"), self.number("PinY")
        width, height = self.number("Width"), self.number("Height")
        if pin_x is None or pin_y is None or width is None or height is None:
            return None
        local_x, local_y = self.number("LocPinX"), self.number("LocPinY")
        return Box(pin_x - (width / 2 if local_x is None else local_x),
                   pin_y - (height / 2 if local_y is None else local_y), abs(width), abs(height))

    def end(self, which: str) -> Point | None:
        x, y = self.number(f"{which}X"), self.number(f"{which}Y")
        return None if x is None or y is None else (x, y)

    def descendants(self) -> Iterator[_Shape]:
        for child in self.children:
            yield child
            yield from child.descendants()

    def ancestors(self) -> Iterator[_Shape]:
        parent = self.parent
        while parent is not None:
            yield parent
            parent = parent.parent


def _text(element: ElementTree.Element) -> str | None:
    found = element.find(f"{_V}Text")
    return None if found is None else " ".join("".join(found.itertext()).split())


def _cells(element: ElementTree.Element) -> dict[str, str]:
    return {c.get("N", ""): c.get("V", "") for c in element.findall(f"{_V}Cell")}


def _structure(element: ElementTree.Element) -> str:
    for section in element.findall(f"{_V}Section"):
        for row in section.findall(f"{_V}Row"):
            if row.get("N") == "msvStructureType":
                return _cells(row).get("Value", "")
    return ""


@dataclass
class _Master:
    name: str
    shapes: dict[str, ElementTree.Element]
    root: ElementTree.Element | None


def _masters(package: Package) -> dict[str, _Master]:
    listing = "visio/masters/masters.xml"
    if listing not in package.names:
        return {}
    relations = package.relations(listing)
    found = {}
    for master in package.xml(listing).findall(f"{_V}Master"):
        link = master.find(f"{_V}Rel")
        target = relations.get(link.get(f"{R}id", ""), ("", ""))[1] if link is not None else ""
        if target not in package.names:
            continue
        contents = package.xml(target)
        roots = contents.findall(f"{_V}Shapes/{_V}Shape")
        found[master.get("ID", "")] = _Master(
            master.get("NameU") or master.get("Name") or "",
            {s.get("ID", ""): s for s in contents.iter(f"{_V}Shape")},
            roots[0] if roots else None)
    return found


def _shapes(element: ElementTree.Element, parent: _Shape | None, masters: dict[str, _Master],
            inherited: _Master | None, media: dict[str, tuple[str, str]]) -> list[_Shape]:
    shapes = []
    for node in element.findall(f"{_V}Shapes/{_V}Shape"):
        own = masters.get(node.get("Master", ""))
        master = own or inherited
        base = None
        if master is not None:
            base = (master.shapes.get(node.get("MasterShape", "")) if node.get("MasterShape")
                    else own.root if own else None)
        cells = _cells(base) if base is not None else {}
        cells.update(_cells(node))
        text = _text(node)
        if text is None and base is not None:
            text = _text(base)
        link = node.find(f"{_V}ForeignData/{_V}Rel")
        shape = _Shape(
            node.get("ID", ""), parent, node.get("Type", "Shape"), cells, text or "",
            own.name if own else node.get("NameU", ""),
            _structure(node) or (_structure(base) if base is not None else ""),
            media.get(link.get(f"{R}id", ""), (None, None))[1] if link is not None else None)
        shape.children = _shapes(node, shape, masters, master, media)
        shapes.append(shape)
    return shapes


def _arrow(shape: _Shape) -> tuple[bool, str]:
    """(whether the line points from its end to its begin, which way it points)."""
    heads = {end: (shape.number(f"{end}Arrow") or 0) > 0 for end in _ENDS}
    if "BeginArrow" not in shape.cells and "EndArrow" not in shape.cells:
        # The head comes from a style, which is not read: Visio draws a connector from its
        # begin to its end.
        return False, FORWARD
    if heads["Begin"] and heads["End"]:
        return False, BOTH
    if heads["Begin"]:
        return True, FORWARD
    return False, FORWARD if heads["End"] else UNDIRECTED


def _connects(root: ElementTree.Element) -> dict[str, dict[str, str]]:
    """{connector: {`Begin` or `End`: the shape that end is glued to}}."""
    found: dict[str, dict[str, str]] = {}
    for connect in root.findall(f"{_V}Connects/{_V}Connect"):
        cell = connect.get("FromCell", "")
        for end in _ENDS:
            if cell.startswith(end):
                found.setdefault(connect.get("FromSheet", ""), {})[end] = connect.get("ToSheet", "")
    return found


def _is_connector(shape: _Shape, glued: dict[str, dict[str, str]]) -> bool:
    if shape.key in glued:
        return True
    heads = any((shape.number(f"{end}Arrow") or 0) > 0 for end in _ENDS)
    return shape.line and (heads or "connector" in shape.master.casefold())


def _stands_for(shape: _Shape) -> _Shape:
    """The shape a connector glued to `shape` joins: itself, or the group around it that has a
    text when it has none."""
    for candidate in (shape, *shape.ancestors()):
        if candidate.text and not candidate.container:
            return candidate
    return shape


def _page(number: int, name: str, root: ElementTree.Element, shapes: list[_Shape]) -> Page:
    page = Page(number, name)
    ordered = [s for top in shapes for s in (top, *top.descendants())]
    by_key = {s.key: s for s in ordered}
    glued = _connects(root)
    connectors = [s for s in ordered if _is_connector(s, glued)]
    inside_connector = {d.key for s in connectors for d in s.descendants()}
    drawn = {s.key for s in connectors}
    # The nodes: what a connector joins, and every other shape that has a text of its own.
    joined = {_stands_for(by_key[target]).key
              for ends in glued.values() for target in ends.values() if target in by_key}
    nodes: dict[str, Node] = {}
    parts: dict[str, str] = {}
    for shape in ordered:
        if shape.key in drawn or shape.key in inside_connector or (
                shape.picture and shape.key not in joined):
            continue
        above = next((a for a in shape.ancestors() if a.key in nodes), None)
        if shape.key in joined or (
                above is None and shape.text and not (shape.container or shape.heading)):
            nodes[shape.key] = Node(shape.key, shape.text)
        elif above is not None:
            parts[shape.key] = above.key
    boxes = {key: box for key in nodes if (box := by_key[key].box()) is not None}
    edges: dict[str, Edge] = {}
    for shape in connectors:
        ends: dict[str, str] = {}
        derivation, how = EXACT, ""
        for end in _ENDS:
            target = glued.get(shape.key, {}).get(end)
            if target in by_key:
                if (key := _stands_for(by_key[target]).key) in nodes:
                    ends[end] = key
                continue
            point = shape.end(end) if shape.parent is None else None
            found = at_point(point, boxes, _TOLERANCE) if point else None
            if found is not None:
                ends[end] = found
                derivation = GEOMETRIC
                how = f"the {end.lower()} of the connector is not glued; it lies at this shape"
        if len(ends) == 2 and (derivation == EXACT or ends["Begin"] != ends["End"]):
            backwards, arrow = _arrow(shape)
            source, target = (ends["End"], ends["Begin"]) if backwards else (
                ends["Begin"], ends["End"])
            edges[shape.key] = Edge(shape.key, source, target, derivation, arrow, shape.text,
                                    how=how)
    page.nodes = list(nodes.values())
    page.edges = list(edges.values())
    for shape in ordered:
        key = shape.key
        if shape.picture:
            page.pictures.append(Picture(key, shape.picture))
        if key in edges:
            page.recorded(key, "edge", shape.text)
        elif key in drawn:
            what = "one end" if key in glued or shape.number("BeginX") is not None else "no end"
            page.gap(key, "connector",
                     f"a connector whose {what} cannot be found: it joins no known shape",
                     shape.text)
        elif key in nodes:
            page.recorded(key, "node", shape.text)
        elif shape.picture:
            page.recorded(key, "picture", shape.text)
        elif key in parts:
            owner = nodes[parts[key]]
            if shape.text and shape.text != owner.label:
                owner.detail.append(shape.text)
                page.recorded(key, "part", shape.text)
            else:
                page.left_out(key, "part", f"a drawing part of shape {owner.key} that adds no "
                              "text of its own")
        elif shape.text:
            role = ("container" if shape.container else
                    "heading" if shape.heading else "text")
            page.labels.append(Label(key, shape.text, role))
            page.recorded(key, role, shape.text)
        elif any(d.text or d.key in nodes or d.picture for d in shape.descendants()):
            page.recorded(key, "group")
        else:
            page.left_out(key, "shape", "a shape with no text that no connector joins")
    return page


def read_visio(data: bytes) -> Drawing:
    package = Package(data)
    listing = "visio/pages/pages.xml"
    masters = _masters(package)
    inherited = [_text(s) or "" for m in masters.values() for s in m.shapes.values()]
    relations = package.relations(listing)
    drawing = Drawing()
    for number, entry in enumerate(package.xml(listing).findall(f"{_V}Page"), 1):
        link = entry.find(f"{_V}Rel")
        part = relations.get(link.get(f"{R}id", ""), ("", ""))[1] if link is not None else ""
        name = entry.get("Name") or entry.get("NameU") or f"Page {number}"
        if part not in package.names:
            page = Page(number, name)
            page.gap("0", "page", "the package does not hold the content of this page")
            drawing.pages.append(page)
            continue
        root = package.xml(part)
        shapes = _shapes(root, None, masters, None, package.relations(part))
        page = _page(number, name, root, shapes)
        if entry.get("Background") == "1":
            page = _background(page)
        check_shapes(page, [_text(s) or "" for s in root.iter(f"{_V}Shape")], inherited)
        drawing.pages.append(page)
    return drawing


def _background(page: Page) -> Page:
    """A background page is a frame that other pages show behind their own shapes."""
    left = Page(page.number, page.name, background=True)
    for element in page.elements:
        left.left_out(element.key, element.role, "a shape of a background page", element.text)
    left.pictures = page.pictures
    return left
