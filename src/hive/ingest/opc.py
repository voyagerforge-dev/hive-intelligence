"""An Office package (DOCX, PPTX, VSDX) read part by part, as the readers of this package need it.

A package is untrusted: a part that is too large or declares a document type is refused.
"""
from __future__ import annotations

import hashlib
import io
import posixpath
import re
import zipfile
from collections.abc import Iterator
from typing import IO
from xml.etree import ElementTree

# A part of a real document is far smaller. A larger one is a decompression bomb.
_PART_BYTES = 256 * 1024 * 1024
_DOCTYPE_MARKER = b"<!doctype"

R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
_RELATION = "{http://schemas.openxmlformats.org/package/2006/relationships}Relationship"
_SLIDE_ID = "{http://schemas.openxmlformats.org/presentationml/2006/main}sldId"
# A package saved as Strict Open XML names the same elements under other namespaces.
_STRICT = tuple(
    (f"http://purl.oclc.org/ooxml/{strict}".encode(),
     f"http://schemas.openxmlformats.org/{usual}".encode())
    for strict, usual in (
        ("wordprocessingml/main", "wordprocessingml/2006/main"),
        ("presentationml/main", "presentationml/2006/main"),
        ("drawingml/main", "drawingml/2006/main"),
        ("officeDocument/relationships", "officeDocument/2006/relationships"),
    ))


class PackageError(ValueError):
    """A part of the package cannot be read safely."""


class SafeXmlStream:
    """Bounded binary stream over an OPC XML member that refuses oversized reads and `<!DOCTYPE`."""

    def __init__(self, raw: IO[bytes], name: str, max_bytes: int = _PART_BYTES):
        self._raw = raw
        self._name = name
        self._max_bytes = max_bytes
        self._read = 0
        self._tail = b""

    def read(self, size: int = -1) -> bytes:
        chunk_size = 65536 if size is None or size < 0 else size
        data = self._raw.read(chunk_size)
        if not data:
            return data
        self._read += len(data)
        if self._read > self._max_bytes:
            raise PackageError(f"part {self._name} is larger than {self._max_bytes} bytes")
        window = (self._tail + data).lower()
        if _DOCTYPE_MARKER in window:
            raise PackageError(f"part {self._name} declares a document type")
        self._tail = data[-(len(_DOCTYPE_MARKER) - 1):]
        return data


def open_xml_stream(archive: zipfile.ZipFile, name: str,
                    max_bytes: int = _PART_BYTES) -> tuple[IO[bytes], SafeXmlStream]:
    """Open an XML zip member with a streaming byte cap and `<!DOCTYPE` check."""
    info = archive.getinfo(name)
    raw = archive.open(info, "r")
    return raw, SafeXmlStream(raw, name, max_bytes)


def resolve_part(base_part: str, target: str) -> str:
    """Resolve an internal OPC relationship target without allowing traversal outside the package."""
    if target.startswith("/"):
        resolved = posixpath.normpath(target.lstrip("/"))
    else:
        directory = posixpath.dirname(base_part)
        resolved = posixpath.normpath(posixpath.join(directory, target))
    if resolved.startswith(("..", "/")):
        raise PackageError(f"part target {target!r} escapes the package")
    return resolved


class Package:
    """The parts of an Office file, each read within limits."""

    def __init__(self, data: bytes):
        self.zip = zipfile.ZipFile(io.BytesIO(data))
        self.names = set(self.zip.namelist())

    def read(self, name: str) -> bytes:
        size = self.zip.getinfo(name).file_size
        if size > _PART_BYTES:
            raise PackageError(f"part {name} is larger than {_PART_BYTES} bytes")
        return self.zip.read(name)

    def source(self, name: str) -> bytes:
        """An XML part that is safe to parse, in the usual namespaces."""
        data = self.read(name)
        # An Office part never declares a document type, and entities need one.
        if b"<!DOCTYPE" in data:
            raise PackageError(f"part {name} declares a document type")
        if b"purl.oclc.org/ooxml" in data:
            for strict, usual in _STRICT:
                data = data.replace(strict, usual)
        return data

    def xml(self, name: str) -> ElementTree.Element:
        return ElementTree.fromstring(self.source(name))

    def main_part(self, usual: str) -> str:
        """The part the package itself names as its document."""
        if "_rels/.rels" in self.names:
            for relation in self.xml("_rels/.rels").iter(_RELATION):
                if relation.get("Type", "").endswith("/officeDocument"):
                    return relation.get("Target", "").lstrip("/")
        return usual

    def relations(self, part: str) -> dict[str, tuple[str, str]]:
        """{relationship id: (the kind, the target part)}."""
        directory, _, name = part.rpartition("/")
        listing = f"{directory}/_rels/{name}.rels"
        if listing not in self.names:
            return {}
        found = {}
        for relation in self.xml(listing).iter(_RELATION):
            target = relation.get("Target", "")
            if relation.get("TargetMode") != "External":
                target = (target.lstrip("/") if target.startswith("/")
                          else posixpath.normpath(f"{directory}/{target}"))
            found[relation.get("Id", "")] = (relation.get("Type", "").rpartition("/")[2], target)
        return found

    def digest(self, name: str) -> str | None:
        return hashlib.sha256(self.read(name)).hexdigest() if name in self.names else None

    def slides(self) -> list[str]:
        """The slide parts of a PPTX in the order of the presentation."""
        main = self.main_part("ppt/presentation.xml")
        relations = self.relations(main)
        listed = [relations[rid][1] for entry in self.xml(main).iter(_SLIDE_ID)
                  for rid in [entry.get(f"{R}id", "")] if rid in relations]
        if listed:
            return [part for part in listed if part in self.names]
        numbered = [(int(m.group(1)), name) for name in self.names
                    for m in [re.fullmatch(r"ppt/slides/slide(\d+)\.xml", name)] if m]
        return [name for _, name in sorted(numbered)]


def walk(element: ElementTree.Element, prune: frozenset[str]) -> Iterator[ElementTree.Element]:
    """Every descendant in document order, without the subtrees whose tag is in `prune`."""
    pending = list(reversed(element))
    while pending:
        node = pending.pop()
        if node.tag in prune:
            continue
        yield node
        pending.extend(reversed(node))
