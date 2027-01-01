"""What Docling 2.156.0 returns for a small Word package, as far as tracked changes go.

It reads the runs of a paragraph, also those in a hyperlink or a tracked insertion. It drops
deleted text with no mark and loses moved text. Footers come back on the furniture layer.
"""
from __future__ import annotations

import io
import zipfile
from xml.etree import ElementTree

from tests.ingest.doclingjson import Doc

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_UNSEEN = (f"{_W}del", f"{_W}moveFrom", f"{_W}moveTo", f"{_W}pPr", f"{_W}rPr")


def _text(element: ElementTree.Element) -> str:
    found = []
    for child in element:
        if child.tag == f"{_W}t":
            found.append(child.text or "")
        elif child.tag not in _UNSEEN:
            found.append(_text(child))
    return "".join(found)


def _blocks(element: ElementTree.Element):
    for child in element:
        if child.tag == f"{_W}p" and child.find(f".//{_W}p") is not None:
            yield from _blocks(child)
        elif child.tag in (f"{_W}p", f"{_W}tbl"):
            yield child
        elif child.tag not in _UNSEEN:
            yield from _blocks(child)


def read(data: bytes) -> dict:
    """The DoclingDocument of a package that `docxbuild.docx` wrote."""
    package = zipfile.ZipFile(io.BytesIO(data))
    doc = Doc()
    body = ElementTree.fromstring(package.read("word/document.xml")).find(f"{_W}body")
    for block in _blocks(body):
        if block.tag == f"{_W}tbl":
            doc.table([["\n".join(_text(p) for p in cell.findall(f"{_W}p"))
                        for cell in row.findall(f"{_W}tc")]
                       for row in block.iter(f"{_W}tr")])
            continue
        style = block.find(f"{_W}pPr/{_W}pStyle")
        name = style.get(f"{_W}val") if style is not None else ""
        text = _text(block)
        if name.startswith("Heading"):
            if text:
                doc.heading(text, level=int(name[-1]))
        else:
            doc.text(text)
    for part in sorted(package.namelist()):
        if part.startswith("word/footer"):
            group = doc.furniture("page footer")
            for paragraph in ElementTree.fromstring(package.read(part)).iter(f"{_W}p"):
                doc.text(_text(paragraph), parent=group, layer="furniture")
    return doc.json()
