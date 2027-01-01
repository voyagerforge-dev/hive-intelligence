"""A small XML tree that keeps where each element stands in the text.

A record holds the source of a schema or an operation as it is written. Serialising a parsed
tree again would rename namespace prefixes, and a QName in an attribute value would then name
nothing. So the tree keeps offsets and a record takes the original characters.
"""
from __future__ import annotations

import codecs
import re
import xml.parsers.expat
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from hive.apispec.load import WSDL11_NS, WSDL20_NS, XSD_NS, decode
from hive.apispec.model import SpecError

XML_NS = "http://www.w3.org/XML/1998/namespace"
_DECLARED = re.compile(rb"""\A\s*<\?xml[^>]*?encoding\s*=\s*["']([A-Za-z0-9._-]+)["']""")
_ATTRIBUTE = re.compile(rb"""([^\s=<>/"']+)\s*=\s*("[^"]*"|'[^']*')""")
_UTF16 = (codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)


def _encoding(data: bytes) -> str:
    if data.startswith(_UTF16):
        return "utf-16"
    declared = _DECLARED.match(data.removeprefix(codecs.BOM_UTF8))
    encoding = declared.group(1).decode("ascii") if declared else "utf-8"
    return "utf-8-sig" if encoding.lower().replace("-", "") in ("utf8", "utf16") else encoding


def text_of(data: bytes) -> str:
    """The characters of an XML file, in the encoding it declares."""
    if data.startswith(_UTF16):
        return decode(data)
    encoding = _encoding(data)
    try:
        return data.decode(encoding)
    except (LookupError, UnicodeDecodeError) as error:
        raise SpecError(f"the XML file cannot be read as {encoding}: {error}") from error


@dataclass(eq=False)
class Node:
    raw: str
    attributes: dict[str, str]
    namespaces: dict[str, str]
    start: int
    end: int = 0
    children: list[Node] = field(default_factory=list)
    text: list[str] = field(default_factory=list)

    @property
    def local(self) -> str:
        return self.raw.rpartition(":")[2]

    @property
    def namespace(self) -> str:
        prefix = self.raw.rpartition(":")[0]
        if prefix and prefix not in self.namespaces:
            raise SpecError(f"element {self.raw!r} uses an undeclared prefix")
        return self.namespaces.get(prefix, "")

    def qname(self, value: str) -> tuple[str, str]:
        """(namespace, local name) of a QName written in an attribute of this element."""
        prefix, _, local = value.strip().rpartition(":")
        if prefix == "xml":
            return XML_NS, local
        if prefix and prefix not in self.namespaces:
            raise SpecError(f"{value!r} uses an undeclared prefix")
        return self.namespaces.get(prefix, ""), local

    def elements(self, namespace: str, *names: str) -> list[Node]:
        return [c for c in self.children
                if c.namespace == namespace and (not names or c.local in names)]

    def walk(self) -> Iterator[Node]:
        pending = list(reversed(self.children))
        while pending:
            node = pending.pop()
            yield node
            pending.extend(reversed(node.children))

    def all_text(self) -> str:
        parts = list(self.text)
        for node in self.walk():
            parts.extend(node.text)
        return " ".join("".join(parts).split())


class Document:
    def __init__(self, data: bytes):
        self.data = data
        self.text = text_of(data)
        self._bytes = self.text.encode("utf-8")
        self.root = self._parse()

    def _start_tag_end(self, start: int) -> tuple[int, bool]:
        """(offset behind the start tag that opens at `start`, is it self-closing)."""
        data, quote = self._bytes, 0
        for index in range(start, len(data)):
            byte = data[index]
            if quote:
                quote = 0 if byte == quote else quote
            elif byte in (34, 39):
                quote = byte
            elif byte == 62:
                return index + 1, data[index - 1] == 47
        raise SpecError("the XML file ends inside a tag")

    def _parse(self) -> Node:
        parser = xml.parsers.expat.ParserCreate("UTF-8")
        stack: list[Node] = []
        roots: list[Node] = []

        def start(name: str, attributes: dict[str, str]) -> None:
            namespaces = dict(stack[-1].namespaces) if stack else {}
            for key, value in attributes.items():
                if key == "xmlns":
                    namespaces[""] = value
                elif key.startswith("xmlns:"):
                    namespaces[key[6:]] = value
            node = Node(name, dict(attributes), namespaces, parser.CurrentByteIndex)
            (stack[-1].children if stack else roots).append(node)
            stack.append(node)

        def end(_name: str) -> None:
            node = stack.pop()
            behind, closed = self._start_tag_end(node.start)
            if not closed:
                behind = self._bytes.index(b">", parser.CurrentByteIndex) + 1
            node.end = behind

        def characters(data: str) -> None:
            if stack:
                stack[-1].text.append(data)

        def doctype(*_args: object) -> None:
            raise SpecError("the XML file declares a DOCTYPE, which is not read")

        parser.StartElementHandler = start
        parser.EndElementHandler = end
        parser.CharacterDataHandler = characters
        parser.StartDoctypeDeclHandler = doctype
        try:
            parser.Parse(self._bytes, True)
        except xml.parsers.expat.ExpatError as error:
            raise SpecError(f"invalid XML: {error}") from error
        return roots[0]

    def _values(self) -> Iterator[tuple[int, int]]:
        """(start, end) of each documentation element and each default, fixed and enumeration
        value, in the order written."""
        pending = [self.root]
        while pending:
            node = pending.pop()
            if node.local == "documentation" \
                    and node.namespace in (XSD_NS, WSDL11_NS, WSDL20_NS):
                yield node.start, node.end
                continue
            if node.namespace == XSD_NS:
                wanted = (b"value",) if node.local == "enumeration" else (b"default", b"fixed")
                behind = self._start_tag_end(node.start)[0]
                for match in _ATTRIBUTE.finditer(self._bytes, node.start, behind):
                    if match.group(1) in wanted:
                        yield match.span(2)
            pending.extend(reversed(node.children))

    def cleaned(self, clean: Callable[[str, int], str]) -> bytes:
        """The file with `clean(text, line)` in place of the text of each documentation element
        and each default, fixed and enumeration value. Every other character stays."""
        pieces: list[bytes] = []
        done, line = 0, 1
        for start, end in self._values():
            between = self._bytes[done:start]
            line += between.count(b"\n")
            value = self._bytes[start:end]
            pieces += [between, clean(value.decode("utf-8"), line).encode("utf-8")]
            line += value.count(b"\n")
            done = end
        text = b"".join([*pieces, self._bytes[done:]]).decode("utf-8")
        encoding = _encoding(self.data)
        if encoding == "utf-8-sig" and not self.data.startswith(codecs.BOM_UTF8):
            encoding = "utf-8"
        return text.encode(encoding)

    def source(self, node: Node) -> str:
        """The element as it is written in the file."""
        return self._bytes[node.start:node.end].decode("utf-8")

    def shell(self, node: Node, inner: list[str]) -> str:
        """The element with only `inner` inside: its own start tag, so it stays well formed."""
        behind, closed = self._start_tag_end(node.start)
        opening = self._bytes[node.start:behind].decode("utf-8")
        if closed:
            return opening
        return "\n".join([opening, *inner, f"</{node.raw}>"])
