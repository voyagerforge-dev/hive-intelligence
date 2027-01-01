"""Small Visio packages, written part by part. Invented content only."""
from __future__ import annotations

from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from tests.ingest import builders as b

_MAIN = "http://schemas.microsoft.com/office/visio/2012/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_NS = f'xmlns="{_MAIN}" xmlns:r="{_R}"'
_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"


def cells(**values: object) -> str:
    return "".join(f'<Cell N="{name}" V="{value}"/>' for name, value in values.items())


def at(x: float, y: float, width: float = 1.0, height: float = 0.5) -> str:
    """The cells of a shape whose centre is at (x, y), in page units with y upwards."""
    return cells(PinX=x, PinY=y, Width=width, Height=height,
                 LocPinX=width / 2, LocPinY=height / 2)


def line(begin: tuple[float, float], end: tuple[float, float]) -> str:
    return cells(BeginX=begin[0], BeginY=begin[1], EndX=end[0], EndY=end[1])


def shape(number: int, content: str = "", text: str | None = None, *, master: int | None = None,
          master_shape: int | None = None, kind: str = "Shape", children: str = "",
          structure: str = "", name: str = "") -> str:
    attributes = f'ID="{number}" Type="{kind}"'
    if master is not None:
        attributes += f' Master="{master}"'
    if master_shape is not None:
        attributes += f' MasterShape="{master_shape}"'
    if name:
        attributes += f" NameU={quoteattr(name)}"
    inner = content
    if structure:
        inner += (f'<Section N="User"><Row N="msvStructureType"><Cell N="Value" V="{structure}"/>'
                  "</Row></Section>")
    if text is not None:
        inner += f"<Text><cp IX=\"0\"/>{escape(text)}</Text>"
    if children:
        inner += f"<Shapes>{children}</Shapes>"
    return f"<Shape {attributes}>{inner}</Shape>"


def glue(connector: int, end: str, target: int) -> str:
    """`end` is `Begin` or `End`."""
    return (f'<Connect FromSheet="{connector}" FromCell="{end}X" ToSheet="{target}" '
            'ToCell="PinX"/>')


def page(shapes: str, connects: str = "") -> str:
    return (f"<PageContents {_NS}><Shapes>{shapes}</Shapes>"
            f"<Connects>{connects}</Connects></PageContents>")


def _relations(targets: dict[str, tuple[str, str]]) -> str:
    return f'<Relationships xmlns="{_RELS}">' + "".join(
        f'<Relationship Id="{rid}" Type="{_R}/{kind}" Target="{target}"/>'
        for rid, (kind, target) in targets.items()) + "</Relationships>"


def vsdx(path: Path, pages: list[str], masters: dict[int, tuple[str, str]] | None = None,
         background: tuple[int, ...] = (), media: dict[str, bytes] | None = None) -> Path:
    """`pages` are `page()` results. `masters` maps an id to (name, shapes). `background`
    numbers the pages, from 1, that are background pages. `media` maps a relationship id of
    page 1 to the bytes of a picture."""
    masters, media = masters or {}, media or {}
    part, content_type = b.MAIN_PARTS["vsdx"]
    parts: dict[str, bytes | str] = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            f'<Override PartName="/{part}" ContentType="{content_type}"/></Types>'),
        part: f"<VisioDocument {_NS}/>",
    }
    listed, targets = [], {}
    for number, content in enumerate(pages, 1):
        flag = ' Background="1"' if number in background else ""
        listed.append(f'<Page ID="{number - 1}" Name="Page-{number}"{flag}>'
                      f'<Rel r:id="rId{number}"/></Page>')
        targets[f"rId{number}"] = ("page", f"page{number}.xml")
        parts[f"visio/pages/page{number}.xml"] = content
    parts["visio/pages/pages.xml"] = f"<Pages {_NS}>{''.join(listed)}</Pages>"
    parts["visio/pages/_rels/pages.xml.rels"] = _relations(targets)
    if masters:
        parts["visio/masters/masters.xml"] = f"<Masters {_NS}>" + "".join(
            f'<Master ID="{number}" NameU={quoteattr(name)}><Rel r:id="rId{number}"/></Master>'
            for number, (name, _) in masters.items()) + "</Masters>"
        parts["visio/masters/_rels/masters.xml.rels"] = _relations(
            {f"rId{n}": ("master", f"master{n}.xml") for n in masters})
        for number, (_, shapes) in masters.items():
            parts[f"visio/masters/master{number}.xml"] = (
                f"<MasterContents {_NS}><Shapes>{shapes}</Shapes></MasterContents>")
    if media:
        parts["visio/pages/_rels/page1.xml.rels"] = _relations(
            {rid: ("image", f"../media/{rid}.png") for rid in media})
        parts.update({f"visio/media/{rid}.png": data for rid, data in media.items()})
    return b.zip_file(path, parts)


def foreign(number: int, rid: str) -> str:
    return (f'<Shape ID="{number}" Type="Foreign">{at(1, 1)}'
            f'<ForeignData ForeignType="Bitmap"><Rel r:id="{rid}"/></ForeignData></Shape>')
