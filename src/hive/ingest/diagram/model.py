"""What a diagram reader returns: nodes, edges, labels, and one element for every shape.

An edge says how it was derived:

  - `exact`: the source file states it (a Visio Connect element, a PowerPoint connector end);
  - `geometric`: code read it from where the shapes lie;
  - `transcribed`: Claude read it from a picture.

A picture whose text records code reads, but whose lines it does not, has labels only:
`labels-only`.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from hive.ingest.ledger import GAP, LEFT_OUT, RECORDED
from hive.ingest.names import shown

EXACT, GEOMETRIC, LABELS_ONLY, TRANSCRIBED = "exact", "geometric", "labels-only", "transcribed"
DERIVATIONS = (EXACT, GEOMETRIC, LABELS_ONLY, TRANSCRIBED)
# Which way an edge points: from source to target, both ways, or no arrow head at all.
FORWARD, BOTH, UNDIRECTED = "forward", "both", "none"


@dataclass
class Node:
    key: str
    label: str
    # Text of the parts of the node that its label does not hold.
    detail: list[str] = field(default_factory=list)


@dataclass
class Edge:
    # The shape that draws the edge.
    key: str
    source: str
    target: str
    derivation: str
    arrow: str = FORWARD
    label: str = ""
    detail: list[str] = field(default_factory=list)
    # The shape that holds the label, when the connector or arrow does not.
    label_key: str | None = None
    # How a geometric edge was found, for the record and for whoever checks it.
    how: str = ""


@dataclass
class Label:
    """Text of the drawing that belongs to no node: a title, a note, the name of a lane."""

    key: str
    text: str
    role: str
    # Where it stands, as a part of the width and height of a picture.
    x: float | None = None
    y: float | None = None


@dataclass
class Element:
    """One shape and what became of it."""

    key: str
    state: str
    role: str
    reason: str | None = None
    actor: str | None = None
    text: str | None = None


@dataclass(frozen=True)
class Picture:
    """A picture that a page shows, by the part of the package that holds it."""

    key: str
    part: str
    alt: str = ""


@dataclass
class Page:
    number: int
    name: str
    title: str = ""
    nodes: list[Node] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)
    labels: list[Label] = field(default_factory=list)
    elements: list[Element] = field(default_factory=list)
    pictures: list[Picture] = field(default_factory=list)
    # A page that other pages show behind their own shapes.
    background: bool = False

    def recorded(self, key: str, role: str, text: str | None = None) -> None:
        self.elements.append(Element(key, RECORDED, role, text=text or None))

    def left_out(self, key: str, role: str, reason: str, text: str | None = None) -> None:
        self.elements.append(Element(key, LEFT_OUT, role, reason, "code", text or None))

    def gap(self, key: str, role: str, reason: str, text: str | None = None) -> None:
        self.elements.append(Element(key, GAP, role, reason, text=text or None))


@dataclass
class Drawing:
    pages: list[Page] = field(default_factory=list)

    def texts(self) -> list[str]:
        """Every text of the drawing, as a transcription or a judgment may be checked against."""
        found: list[str] = []
        for page in self.pages:
            found.append(page.title)
            found += [t for node in page.nodes for t in (node.label, *node.detail)]
            found += [t for edge in page.edges for t in (edge.label, *edge.detail)]
            found += [label.text for label in page.labels]
            found += [e.text for e in page.elements if e.text]
        return [t for t in dict.fromkeys(found) if t]


def mermaid_text(label: str) -> str:
    return " ".join(shown(label).split()).replace('"', "'").replace("|", "/")


def mermaid(nodes: list[dict], edges: list[dict]) -> str:
    """A rendering of a record's nodes and edges. A rejected edge is not drawn, and a node
    whose label is rejected is drawn with its id."""
    if not nodes:
        return ""
    lines = ["flowchart LR"]
    names = {node["id"]: f"N{number}" for number, node in enumerate(nodes, 1)}
    for node in nodes:
        rejected = node.get("review", {}).get("state") == "rejected"
        label = "" if rejected else mermaid_text(node["label"])
        lines.append(f'  {names[node["id"]]}["{label or node["id"]}"]')
    arrows = {FORWARD: "-->", BOTH: "<-->", UNDIRECTED: "---"}
    for edge in edges:
        if edge.get("review", {}).get("state") == "rejected":
            continue
        label = mermaid_text(edge.get("label", ""))
        middle = arrows[edge.get("arrow", FORWARD)] + (f'|"{label}"|' if label else "")
        lines.append(f'  {names[edge["from"]]} {middle} {names[edge["to"]]}')
    return "\n".join(lines) + "\n"
