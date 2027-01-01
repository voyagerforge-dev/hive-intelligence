"""Slides with shapes at known places, written part by part. Invented content only.

Lengths are in tenths of an inch, so that a drawing reads at a glance.
"""
from __future__ import annotations

from pathlib import Path
from xml.sax.saxutils import escape, quoteattr

from tests.ingest import builders as b
from tests.ingest.docxbuild import _NS, _REL

_RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
UNIT = 91440
SIZE = (133, 75)


def _xfrm(box: tuple[float, float, float, float], tag: str = "a:xfrm", rot: float = 0,
          flip: str = "", children: tuple[float, float, float, float] | None = None) -> str:
    x, y, width, height = (round(v * UNIT) for v in box)
    attributes = f' rot="{round(rot * 60000)}"' if rot else ""
    attributes += "".join(f' flip{axis}="1"' for axis in flip)
    inner = f'<a:off x="{x}" y="{y}"/><a:ext cx="{width}" cy="{height}"/>'
    if children:
        cx, cy, cwidth, cheight = (round(v * UNIT) for v in children)
        inner += f'<a:chOff x="{cx}" y="{cy}"/><a:chExt cx="{cwidth}" cy="{cheight}"/>'
    return f"<{tag}{attributes}>{inner}</{tag}>"


def _body(text: str) -> str:
    if not text:
        return ""
    paragraphs = "".join(f"<a:p><a:r><a:t>{escape(line)}</a:t></a:r></a:p>"
                         for line in text.split("\n"))
    return f"<p:txBody>{paragraphs}</p:txBody>"


def sp(number: int, box: tuple[float, float, float, float] | None, text: str = "",
       prst: str = "rect", textbox: bool = False, placeholder: str | None = None,
       rot: float = 0, flip: str = "", line: str = "", descr: str = "") -> str:
    ph = f'<p:ph type="{placeholder}"/>' if placeholder else ""
    box_flag = ' txBox="1"' if textbox else ""
    properties = ""
    if box is not None:
        properties = _xfrm(box, rot=rot, flip=flip) + f'<a:prstGeom prst="{prst}"/>' + line
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{number}" name="s{number}" descr={quoteattr(descr)}/>'
            f"<p:cNvSpPr{box_flag}/><p:nvPr>{ph}</p:nvPr></p:nvSpPr>"
            f"<p:spPr>{properties}</p:spPr>{_body(text)}</p:sp>")


def text(number: int, box: tuple[float, float, float, float], words: str) -> str:
    return sp(number, box, words, textbox=True)


def heads(head: str = "none", tail: str = "triangle") -> str:
    """`head` is at the start of a line and `tail` at its end."""
    return f'<a:ln><a:headEnd type="{head}"/><a:tailEnd type="{tail}"/></a:ln>'


def connector(number: int, box: tuple[float, float, float, float], start: int | None = None,
              end: int | None = None, line: str = heads(), flip: str = "",
              words: str = "") -> str:
    ends = "".join(f'<a:{tag} id="{target}" idx="0"/>'
                   for tag, target in (("stCxn", start), ("endCxn", end)) if target is not None)
    return (f'<p:cxnSp><p:nvCxnSpPr><p:cNvPr id="{number}" name="c{number}"/>'
            f"<p:cNvCxnSpPr>{ends}</p:cNvCxnSpPr><p:nvPr/></p:nvCxnSpPr>"
            f'<p:spPr>{_xfrm(box, flip=flip)}<a:prstGeom prst="straightConnector1"/>{line}'
            f"</p:spPr>{_body(words)}</p:cxnSp>")


def pic(number: int, box: tuple[float, float, float, float], rid: str, descr: str = "") -> str:
    return (f'<p:pic><p:nvPicPr><p:cNvPr id="{number}" name="p{number}" descr={quoteattr(descr)}/>'
            f'<p:cNvPicPr/><p:nvPr/></p:nvPicPr><p:blipFill><a:blip r:embed="{rid}"/></p:blipFill>'
            f"<p:spPr>{_xfrm(box)}</p:spPr></p:pic>")


def group(number: int, box: tuple[float, float, float, float],
          children: tuple[float, float, float, float], shapes: str) -> str:
    return (f'<p:grpSp><p:nvGrpSpPr><p:cNvPr id="{number}" name="g{number}"/><p:cNvGrpSpPr/>'
            f"<p:nvPr/></p:nvGrpSpPr><p:grpSpPr>{_xfrm(box, children=children)}</p:grpSpPr>"
            f"{shapes}</p:grpSp>")


def graphic(number: int, box: tuple[float, float, float, float], kind: str) -> str:
    return (f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{number}" name="f{number}"/>'
            f'<p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>{_xfrm(box, "p:xfrm")}'
            f'<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/'
            f'{kind}"/></a:graphic></p:graphicFrame>')


def table(number: int, box: tuple[float, float, float, float], rows: list[list[str]]) -> str:
    written = "".join(
        "<a:tr>" + "".join(f"<a:tc><a:txBody><a:p><a:r><a:t>{escape(c)}</a:t></a:r></a:p>"
                           "</a:txBody></a:tc>" for c in row) + "</a:tr>" for row in rows)
    return (f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{number}" name="t{number}"/>'
            f'<p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>{_xfrm(box, "p:xfrm")}'
            '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/'
            f'table"><a:tbl>{written}</a:tbl></a:graphicData></a:graphic></p:graphicFrame>')


def ole(number: int, rid: str, preview: str) -> str:
    """An embedded object and the picture that previews it."""
    box = (10, 10, 40, 30)
    return (f'<p:graphicFrame><p:nvGraphicFramePr><p:cNvPr id="{number}" name="o{number}"/>'
            f'<p:cNvGraphicFramePr/><p:nvPr/></p:nvGraphicFramePr>{_xfrm(box, "p:xfrm")}'
            '<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/presentationml/'
            f'2006/ole"><p:oleObj r:id="{rid}"><p:embed/>{pic(number + 1, box, preview)}'
            "</p:oleObj></a:graphicData></a:graphic></p:graphicFrame>")


def deck(path: Path, slides: list[str], media: dict[str, bytes] | None = None,
         layout: str = "", background: str = "",
         embedded: dict[str, bytes] | None = None,
         order: list[int] | None = None, notes: dict[int, str] | None = None) -> Path:
    """`order` numbers the slide parts that the presentation shows, in the order it shows
    them. `notes` maps the number of a slide part to its speaker notes. `media` maps a relationship id of every slide to the bytes of a picture. `layout` is
    the shape tree of the layout that every slide uses. `background` is the relationship id
    of the picture behind every slide."""
    media = media or {}
    part, content_type = b.MAIN_PARTS["pptx"]
    width, height = (v * UNIT for v in SIZE)
    parts: dict[str, bytes | str] = {
        "[Content_Types].xml": (
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            f'<Override PartName="/{part}" ContentType="{content_type}"/></Types>'),
        part: (f'<p:presentation {_NS}><p:sldIdLst>' + "".join(
            f'<p:sldId id="{255 + n}" r:id="rId{n}"/>'
            for n in order or range(1, len(slides) + 1))
            + f'</p:sldIdLst><p:sldSz cx="{width}" cy="{height}"/></p:presentation>'),
        "ppt/_rels/presentation.xml.rels": f'<Relationships xmlns="{_RELS}">' + "".join(
            f'<Relationship Id="rId{n}" Type="{_REL}/slide" Target="slides/slide{n}.xml"/>'
            for n in range(1, len(slides) + 1)) + "</Relationships>",
    }
    parts.update({f"ppt/media/{rid}.png": data for rid, data in media.items()})
    relations = "".join(
        f'<Relationship Id="{rid}" Type="{_REL}/image" Target="../media/{rid}.png"/>'
        for rid in media)
    for rid, data in (embedded or {}).items():
        parts[f"ppt/embeddings/{rid}.vsdx"] = data
        relations += (f'<Relationship Id="{rid}" Type="{_REL}/package" '
                      f'Target="../embeddings/{rid}.vsdx"/>')
    if layout:
        relations += (f'<Relationship Id="layout" Type="{_REL}/slideLayout" '
                      'Target="../slideLayouts/slideLayout1.xml"/>')
        parts["ppt/slideLayouts/slideLayout1.xml"] = (
            f"<p:sldLayout {_NS}><p:cSld><p:spTree>{layout}</p:spTree></p:cSld></p:sldLayout>")
    behind = background and (f'<p:bg><p:bgPr><a:blipFill><a:blip r:embed="{background}"/>'
                             "</a:blipFill></p:bgPr></p:bg>")
    for number, tree in enumerate(slides, 1):
        parts[f"ppt/slides/slide{number}.xml"] = (
            f"<p:sld {_NS}><p:cSld>{behind}<p:spTree>{tree}</p:spTree></p:cSld></p:sld>")
        own = relations
        if words := (notes or {}).get(number):
            own += (f'<Relationship Id="notes" Type="{_REL}/notesSlide" '
                    f'Target="../notesSlides/notesSlide{number}.xml"/>')
            parts[f"ppt/notesSlides/notesSlide{number}.xml"] = (
                f"<p:notes {_NS}><p:cSld><p:spTree>{sp(2, None, words, placeholder='body')}"
                "</p:spTree></p:cSld></p:notes>")
        parts[f"ppt/slides/_rels/slide{number}.xml.rels"] = (
            f'<Relationships xmlns="{_RELS}">{own}</Relationships>')
    return b.zip_file(path, parts)


def interfaces() -> str:
    """Three systems in columns, two block arrows in each gap, a text under each arrow and a
    title: the layout of a typical interface slide."""
    return (
        text(2, (5, 2, 123, 8), "Widget interfaces\nOrders and stock")
        + sp(3, (6, 13, 22, 58), "Planner", "roundRect")
        + sp(4, (56, 13, 22, 58), "Broker", "roundRect")
        + sp(5, (106, 13, 23, 58), "Warehouse", "roundRect")
        + sp(6, (28, 18, 28, 4), prst="rightArrow")
        + sp(7, (78, 18, 28, 4), prst="rightArrow")
        + text(8, (28, 23, 28, 18), "Orders\nWID_ORD_Q")
        + text(9, (78, 23, 28, 18), "Order lines")
        + sp(10, (78, 45, 28, 4), prst="leftArrow")
        + sp(11, (28, 45, 28, 4), prst="leftArrow")
        + text(12, (78, 50, 28, 18), "Stock\nWID_STK_Q")
        + text(13, (28, 50, 28, 18), "Stock report"))
