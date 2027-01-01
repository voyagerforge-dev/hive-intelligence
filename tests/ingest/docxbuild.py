"""Small Word and PowerPoint packages, written part by part. Invented content only."""
from __future__ import annotations

from pathlib import Path
from xml.sax.saxutils import escape

from tests.ingest import builders as b

_NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:v="urn:schemas-microsoft-com:vml" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main"'
)
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_STYLES = (
    ("Heading1", "heading 1", 0, None), ("Heading2", "heading 2", 1, None),
    ("Chapter", "Chapter", None, "Heading1"), ("TOCHeading", "TOC Heading", None, "Heading1"),
    ("TOC1", "toc 1", None, None),
)


def run(text: str) -> str:
    return f'<w:r><w:t xml:space="preserve">{escape(text)}</w:t></w:r>'


def p(*content: str, style: str | None = None) -> str:
    properties = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f"<w:p>{properties}{''.join(c if c.startswith('<') else run(c) for c in content)}</w:p>"


def inserted(text: str) -> str:
    return f'<w:ins w:id="1">{run(text)}</w:ins>'


def deleted(text: str) -> str:
    return f'<w:del w:id="2"><w:r><w:delText>{escape(text)}</w:delText></w:r></w:del>'


def change(kind: str, number: int, *content: str, author: str | None = "Ada",
           date: str | None = "2030-01-02T03:04:05Z") -> str:
    """A tracked change: `ins`, `del`, `moveFrom` or `moveTo`. Plain strings become runs."""
    tag = "delText" if kind == "del" else "t"
    runs = "".join(c if c.startswith("<") else
                   f'<w:r><w:{tag} xml:space="preserve">{escape(c)}</w:{tag}></w:r>'
                   for c in content)
    who = f' w:author="{author}"' if author else ""
    when = f' w:date="{date}"' if date else ""
    return f'<w:{kind} w:id="{number}"{who}{when}>{runs}</w:{kind}>'


def moved(kind: str, name: str, number: int, *paragraphs: str) -> str:
    """The paragraphs of one end of a move, `From` or `To`, inside the range that names it."""
    return (f'<w:move{kind}RangeStart w:id="{number}" w:name="{name}"/>' + "".join(paragraphs)
            + f'<w:move{kind}RangeEnd w:id="{number}"/>')


def ref(kind: str, number: int) -> str:
    """The mark in the body that refers to a `footnote` or an `endnote`."""
    return f'<w:r><w:{kind}Reference w:id="{number}"/></w:r>'


def note(kind: str, number: int, text: str) -> str:
    return f'<w:{kind} w:id="{number}">{p(text)}</w:{kind}>'


def tc(*paragraphs: str) -> str:
    return f"<w:tc>{''.join(x if x.startswith('<') else p(x) for x in paragraphs)}</w:tc>"


def table(rows: list[list[str]]) -> str:
    return "<w:tbl>" + "".join(
        f"<w:tr>{''.join(tc(c) for c in row)}</w:tr>" for row in rows) + "</w:tbl>"


def blip(rid: str) -> str:
    return f'<w:r><w:drawing><a:blip r:embed="{rid}"/></w:drawing></w:r>'


def twice(rid: str) -> str:
    """A picture written in its modern form and again as a VML copy for old readers."""
    return ('<w:r><mc:AlternateContent><mc:Choice Requires="wps">'
            f'<w:drawing><a:blip r:embed="{rid}"/></w:drawing></mc:Choice><mc:Fallback>'
            f'<w:pict><v:imagedata r:id="{rid}"/></w:pict></mc:Fallback>'
            "</mc:AlternateContent></w:r>")


def docx(path: Path, body: str, header: str = "", footer: str = "",
         media: dict[str, bytes] | None = None, footnotes: str = "",
         endnotes: str = "", note_media: dict[str, bytes] | None = None,
         header_media: dict[str, bytes] | None = None,
         extra: dict[str, bytes] | None = None) -> Path:
    """`media` maps a relationship id to the bytes of a picture. `extra` holds more parts."""
    media = media or {}
    relations = [f'<Relationship Id="{rid}" Type="{_REL}/image" Target="media/{rid}.png"/>'
                 for rid in media]
    parts: dict[str, bytes | str] = {f"word/media/{rid}.png": data for rid, data in media.items()}
    for kind, tag, content in (("header", "hdr", header), ("footer", "ftr", footer)):
        if content:
            relations.append(f'<Relationship Id="{kind}1" Type="{_REL}/{kind}" '
                             f'Target="{kind}1.xml"/>')
            parts[f"word/{kind}1.xml"] = f"<w:{tag} {_NS}>{content}</w:{tag}>"
    for kind, content in (("footnotes", footnotes), ("endnotes", endnotes)):
        if content:
            relations.append(f'<Relationship Id="{kind}" Type="{_REL}/{kind}" '
                             f'Target="{kind}.xml"/>')
            # Word writes this separator into every notes part. It is not a note.
            separator = (f'<w:{kind[:-1]} w:type="separator" w:id="-1"><w:p><w:r><w:separator/>'
                         f"</w:r></w:p></w:{kind[:-1]}>")
            parts[f"word/{kind}.xml"] = f"<w:{kind} {_NS}>{separator}{content}</w:{kind}>"
    if note_media:
        parts.update({f"word/media/{rid}.png": data for rid, data in note_media.items()})
        parts["word/_rels/footnotes.xml.rels"] = (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(f'<Relationship Id="{rid}" Type="{_REL}/image" Target="media/{rid}.png"/>'
                      for rid in note_media) + "</Relationships>")
    if header_media:
        parts.update({f"word/media/{rid}.png": data for rid, data in header_media.items()})
        parts["word/_rels/header1.xml.rels"] = (
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(f'<Relationship Id="{rid}" Type="{_REL}/image" Target="media/{rid}.png"/>'
                      for rid in header_media) + "</Relationships>")
    parts.update(extra or {})
    styles = "".join(
        f'<w:style w:styleId="{sid}"><w:name w:val="{name}"/>'
        + (f'<w:basedOn w:val="{base}"/>' if base else "")
        + (f'<w:pPr><w:outlineLvl w:val="{level}"/></w:pPr>' if level is not None else "")
        + "</w:style>"
        for sid, name, level, base in _STYLES)
    part, content_type = b.MAIN_PARTS["docx"]
    types = ('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
             f'<Override PartName="/{part}" ContentType="{content_type}"/></Types>')
    return b.zip_file(path, {
        "[Content_Types].xml": types,
        part: f"<w:document {_NS}><w:body>{body}</w:body></w:document>",
        "word/styles.xml": f"<w:styles {_NS}>{styles}</w:styles>",
        "word/_rels/document.xml.rels":
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            f'{"".join(relations)}</Relationships>',
        **parts,
    })


def pptx(path: Path, slides: list[str]) -> Path:
    """Each slide is the XML inside its shape tree."""
    part, content_type = b.MAIN_PARTS["pptx"]
    types = ('<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
             f'<Override PartName="/{part}" ContentType="{content_type}"/></Types>')
    parts: dict[str, bytes | str] = {"[Content_Types].xml": types, part: f"<p:presentation {_NS}/>"}
    for number, tree in enumerate(slides, 1):
        parts[f"ppt/slides/slide{number}.xml"] = (
            f"<p:sld {_NS}><p:cSld><p:spTree>{tree}</p:spTree></p:cSld></p:sld>")
    return b.zip_file(path, parts)


def shape(text: str, placeholder: str | None = None) -> str:
    kind = (f'<p:nvSpPr><p:nvPr><p:ph type="{placeholder}"/></p:nvPr></p:nvSpPr>'
            if placeholder else "")
    return (f"<p:sp>{kind}<p:txBody><a:p><a:r><a:t>{escape(text)}</a:t></a:r></a:p>"
            "</p:txBody></p:sp>")
