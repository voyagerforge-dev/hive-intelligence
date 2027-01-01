"""What code finds in one diagram file or one document record: drawings, pictures and gaps.

The result is a "source": plain data that is kept as it is, and from which the records are
built again after each decision. A picture is named by the SHA-256 of its bytes in the source
file, so that every copy of it, in any file, is one picture.
"""
from __future__ import annotations

import hashlib
import json
import re
import zipfile
from collections.abc import Iterable, Sequence
from dataclasses import asdict
from pathlib import Path, PurePosixPath
from typing import Any
from xml.etree import ElementTree

from hive.ingest import images, masking
from hive.ingest import records as records_store
from hive.ingest.credentials import holds_credentials
from hive.ingest.diagram.metafile import read_metafile, text_page
from hive.ingest.diagram.model import Drawing, Page
from hive.ingest.diagram.slides import read_slides
from hive.ingest.diagram.state import DiagramState
from hive.ingest.diagram.visio import read_visio
from hive.ingest.document.probe import Probe, probe, referred_parts, word_parts
from hive.ingest.document.record import picture_content
from hive.ingest.document.text import slug
from hive.ingest.ledger import LEFT_OUT, MASKED
from hive.ingest.names import shown
from hive.ingest.opc import Package, R
from hive.ingest.records import Records

RASTER = frozenset({"png", "jpeg", "gif", "bmp", "tiff", "webp"})
METAFILES = frozenset({"emf", "wmf"})
_V = "{urn:schemas-microsoft-com:vml}"
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
# The elements that hold an embedded object together with the picture that previews it.
_OBJECTS = (f"{_W}object", f"{_P}graphicFrame")
_TEMPLATE_PARTS = re.compile(r"ppt/(?:slideLayouts|slideMasters|notesMasters|handoutMasters)"
                             r"/[^/]+\.xml")
_SLIDE_PART = re.compile(r"ppt/slides/slide\d+\.xml")
_EMBEDDED = re.compile(r"(?:word|ppt)/embeddings/[^/]+\.vsdx", re.IGNORECASE)
# How much of the text around a picture goes with it.
_BEFORE, _AFTER = 600, 300
_PAGE_TEXTS = 40
_FIGURE = re.compile(r"\[\[figure [^\]]+\]\]")
_UNSHOWN = "only a slide that the presentation does not show refers to it"
_UNNAMED = "no slide refers to it"
_UNUSED = "no content of the document refers to it"
_REMOVED = "only content that a tracked change removed refers to it"
# What the readers raise on a file that they cannot read.
UNREADABLE: tuple[type[Exception], ...] = (
    ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError, OSError,
    NotImplementedError, RuntimeError, zipfile.BadZipFile, ElementTree.ParseError)


class Source:
    """What one reading adds. `paths` are the files with this content."""

    def __init__(self, state: DiagramState, key: str, paths: Sequence[str], sha256: str,
                 namespace: str):
        self.state = state
        self.namespace = namespace
        self.paths = [str(p) for p in paths]
        # The count of a presentation, whose tables mark secret values.
        self.counted: Probe | None = None
        self.found: dict[str, Any] = {
            "key": key, "paths": self.paths, "sha256": sha256, "drawings": [], "pictures": [],
            "gaps": [], "left_out": []}

    def kept(self) -> dict[str, Any]:
        """What was found, as the job keeps it: without its secrets, each listed as left out."""
        found, masked = masking.reading(self.found, self.counted)
        found["left_out"] += [{
            "id": f"{shown(self.paths[0])}#mask-{number}", "kind": MASKED, "path": self.paths[0],
            "location": location, "label": span.label, "detector": span.detector,
            "reason": f"a secret value is masked: {span.detector}",
        } for number, (location, span) in enumerate(masked, 1)]
        return found

    def diagram_id(self, name: str) -> str:
        return "/".join(p for p in (self.namespace, "diagram", name) if p)

    def gap(self, key: str, reason: str) -> None:
        self.found["gaps"].append({"id": f"{shown(self.paths[0])}#{key}", "path": self.paths[0],
                                   "reason": reason})

    def left_out(self, key: str, kind: str, reason: str) -> None:
        self.found["left_out"].append({
            "id": f"{shown(self.paths[0])}#{key}", "kind": kind, "path": self.paths[0],
            "reason": reason})

    def drawing(self, name: str, version: str, fmt: str, drawing: Drawing) -> str:
        """Returns the id that cards cite."""
        identity, copy = self.diagram_id(name), 2
        while any(d["id"] == identity for d in self.found["drawings"]):
            identity, copy = f"{self.diagram_id(name)}-{copy}", copy + 1
        self.found["drawings"].append({
            "id": identity, "version": version, "format": fmt, "paths": self.paths,
            "pages": [asdict(page) for page in drawing.pages],
            "credential": holds_credentials(drawing.texts())})
        return f"{identity}@{version}"

    def picture(self, data: bytes, places: Iterable[dict[str, Any]], *, furniture: bool = False,
                classes: dict | None = None, rendering: bytes | None = None,
                preview: str | None = None) -> None:
        """A picture and the places that show it. `rendering` is a picture of it that the
        reader drew, for bytes that no session can open."""
        digest = hashlib.sha256(data).hexdigest()
        raster = images.size(data)
        page: Page | None = None
        view = None
        dhash: str | None = None
        if raster:
            fmt, width, height = raster
            view = images.openable(data)
            dhash = images.dhash(data)
        else:
            fmt, width, height = images.metafile_format(data) or "unknown", 0, 0
            page = text_page(data)
            if page is None and rendering and not images.blank(rendering):
                view = images.openable(rendering)
                dhash = images.dhash(rendering)
        saved = self.state.save_picture(digest, *view) if view else None
        texts = [e.text for e in page.elements if e.text] if page else []
        for place in places:
            self.found["pictures"].append({
                "sha256": digest, "dhash": dhash, "format": fmt, "width": width, "height": height,
                "view": saved, "classes": classes, "furniture": furniture, "preview": preview,
                "page": asdict(page) if page else None,
                "credential": holds_credentials(texts), "place": place})


def _drawing_pictures(source: Source, data: bytes, drawing: Drawing) -> None:
    package = Package(data)
    for page in drawing.pages:
        texts = list(dict.fromkeys(
            [node.label for node in page.nodes] + [label.text for label in page.labels]))
        for picture in page.pictures:
            if picture.part not in package.names:
                source.gap(f"p{page.number}-{picture.key}",
                           "the file does not hold the picture that this shape shows")
                continue
            source.picture(package.read(picture.part), [
                {"path": path, "page": page.number, "shape": picture.key, "title": page.title,
                 "alt": picture.alt, "context": [t for t in texts if t][:_PAGE_TEXTS]}
                for path in source.paths], furniture=page.background)


def _images_of(package: Package, parts: Iterable[str]) -> Iterable[tuple[str, str]]:
    """(part that shows it, picture part) for every picture that one of `parts` names."""
    for part in parts:
        for kind, target in package.relations(part).values():
            if kind == "image" and target in package.names:
                yield part, target


def _furniture(source: Source, package: Package, parts: Iterable[str]) -> None:
    for part, target in sorted(set(_images_of(package, parts))):
        source.picture(package.read(target),
                       [{"path": path, "part": part} for path in source.paths], furniture=True)


def _backgrounds(source: Source, package: Package, slides: Sequence[str]) -> None:
    """The pictures that slides show behind their shapes."""
    found = set()
    for part in slides:
        behind = package.xml(part).find(f"{_P}cSld/{_P}bg")
        relations = package.relations(part)
        for node in () if behind is None else behind.iter():
            target = relations.get(node.get(f"{R}embed", ""), ("", ""))[1]
            if target in package.names:
                found.add((part, target))
    for part, target in sorted(found):
        source.picture(package.read(target),
                       [{"path": path, "part": part} for path in source.paths], furniture=True)


def _embeddings(package: Package) -> set[str]:
    return {n for n in package.names if _EMBEDDED.fullmatch(n)}


def _embedded(source: Source, package: Package, parts: Iterable[str], name: str,
              version: str) -> dict[str, str]:
    """Read the Visio drawings embedded in an Office file. Returns {part: the drawing's id}."""
    read: dict[str, str] = {}
    for part in sorted(parts):
        stem = slug(PurePosixPath(part).stem)
        try:
            data = package.read(part)
            drawing = read_visio(data)
        except Exception as error:  # noqa: BLE001 - the parsers raise many types on hostile bytes
            source.gap(part, f"the embedded drawing cannot be read: {type(error).__name__}")
            continue
        read[part] = source.drawing(f"{name}.{stem}", version, "vsdx", drawing)
        _drawing_pictures(source, data, drawing)
    return read


def _previews(package: Package, parts: Iterable[str],
              embedded: dict[str, str]) -> dict[str, str]:
    """{picture part: drawing id} for the pictures that preview an embedded drawing."""
    if not embedded:
        return {}
    found: dict[str, str] = {}
    for part in parts:
        relations = package.relations(part)
        for element in package.xml(part).iter():
            if element.tag not in _OBJECTS:
                continue
            named = [relations[value] for node in element.iter()
                     for key, value in node.attrib.items()
                     if key.startswith(R) and value in relations]
            drawing = next((embedded[t] for _, t in named if t in embedded), None)
            if drawing:
                found.update({t: drawing for kind, t in named
                              if kind == "image" and t in package.names})
    return found


def _targets(package: Package, parts: Iterable[str]) -> set[str]:
    return {target for part in parts for _, target in package.relations(part).values()}


def _unshown(source: Source, package: Package, slides: Sequence[str],
             templates: Sequence[str]) -> None:
    """List the pictures and embedded drawings of a presentation that stay unread because no
    slide that it shows refers to them."""
    others = [n for n in package.names if _SLIDE_PART.fullmatch(n) and n not in slides]
    read = _targets(package, [*slides, *templates])
    for part in sorted({target for _, target in _images_of(package, others)} - read):
        source.left_out(part, "picture", _UNSHOWN)
    named = _targets(package, others)
    for part in sorted(_embeddings(package) - _targets(package, slides)):
        source.left_out(part, "drawing", _UNSHOWN if part in named else _UNNAMED)


def read_file(source: Source, name: str, version: str, fmt: str, data: bytes) -> None:
    """Read one file that the diagram handler holds. Raises when its format has a reader and
    the file cannot be read."""
    if fmt in ("vsdx", "pptx"):
        drawing = read_visio(data) if fmt == "vsdx" else read_slides(data)
        if not drawing.pages:
            raise ValueError("the file holds no page")
        source.drawing(name, version, fmt, drawing)
        _drawing_pictures(source, data, drawing)
        if fmt == "pptx":
            source.counted = probe(data, fmt)
            package = Package(data)
            slides = package.slides()
            templates = [n for n in package.names if _TEMPLATE_PARTS.fullmatch(n)]
            _furniture(source, package, templates)
            _backgrounds(source, package, slides)
            embedded = _embedded(source, package,
                                 _embeddings(package) & _targets(package, slides), name, version)
            previews = _previews(package, slides, embedded)
            for part, cite in sorted(previews.items()):
                source.picture(package.read(part), [{"path": path} for path in source.paths],
                               preview=cite)
            _unshown(source, package, slides, templates)
    elif fmt in METAFILES:
        page = read_metafile(data, fmt)
        source.drawing(name, version, fmt, Drawing([page]))
    elif fmt in RASTER:
        source.picture(data, [{"path": path} for path in source.paths])
    else:
        source.gap("file", f"no reader for {fmt} yet: the file is not read")


def _body(text: str) -> list[str]:
    """The blocks of a record's text, without its front matter."""
    parts = text.split("---\n", 2)
    return [b for b in (parts[2] if len(parts) == 3 else text).split("\n\n") if b.strip()]


def _around(blocks: Sequence[str], figure: str) -> list[str]:
    """The text before and after the marker of a figure, up to the next figures."""
    at = next((n for n, b in enumerate(blocks) if b.strip().startswith(f"[[figure {figure}]]")),
              None)
    if at is None:
        return []
    before: list[str] = []
    size = 0
    for block in reversed(blocks[:at]):
        if _FIGURE.match(block.strip()) or size >= _BEFORE:
            break
        before.insert(0, block.strip()[-(_BEFORE - size):])
        size += len(block)
    after = []
    if at + 1 < len(blocks) and not _FIGURE.match(blocks[at + 1].strip()):
        after = [blocks[at + 1].strip()[:_AFTER]]
    return before + after


def read_record(source: Source, records: Records, version: Path, name: str, fmt: str,
                data: bytes) -> None:
    """Collect the pictures of a document record, and for an Office file what its package holds
    beside the text: the pictures of page headers and footers, and embedded drawings."""
    header = records.header(version)
    elements = {str(e["id"]): e for e in records.elements(version)}
    rendered = {}
    converted = json.loads((version / records_store.DOCLING).read_text(encoding="utf-8"))
    for picture in converted.get("pictures", []):
        if content := picture_content(picture):
            rendered[hashlib.sha256(content).hexdigest()] = content
    package = Package(data) if fmt in ("docx", "pptx") else None
    previews: dict[str, str] = {}
    if package is not None and fmt == "docx":
        main = package.main_part("word/document.xml")
        _furniture(source, package, (target for kind, target in package.relations(main).values()
                                     if kind in ("header", "footer") and target in package.names))
        kept, removed = referred_parts(data)
        drawings = _embeddings(package)
        for part in sorted(drawings - kept):
            source.left_out(part, "drawing", _REMOVED if part in removed else _UNUSED)
        embedded = _embedded(source, package, drawings & kept, name, header["version"])
        previews = _previews(package, [main, *(part for _, part in word_parts(package, main))],
                             embedded)
    blocks = _body((version / records_store.TEXT).read_text(encoding="utf-8"))
    titles = {s["id"]: s["title"] for s in header["sections"]}
    for figure in header["figures"]:
        element = elements[f"{header['cite']}#{figure['id']}"]
        if element["state"] == LEFT_OUT:
            continue
        image = figure.get("image")
        rendering = rendered.get(image["sha256"]) if image else None
        named = figure.get("source")
        content = (package.read(named["part"])
                   if package is not None and named and named["part"] in package.names else None)
        if content is None:
            content, rendering = rendering, None
        if content is None:
            continue
        context = _around(blocks, figure["id"])
        places = [{
            "path": path, "record": header["cite"],
            "version": version.relative_to(records.job).as_posix(), "figure": figure["id"],
            "section": titles.get(figure["section"], ""), "caption": figure.get("caption") or "",
            "context": context, "found": figure.get("text") or [],
            "original": {"state": element["state"], "reason": element.get("reason")},
        } for path in source.paths]
        source.picture(content, places, classes=figure.get("class"), rendering=rendering,
                       preview=previews.get(named["part"]) if named else None)
