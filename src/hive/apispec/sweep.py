"""Mask the secrets inside the text of API sources, after the credentials were left out in place.

Where a string stands decides which rules of `mask` read it:

| Where | Rules |
|---|---|
| a documentation value: `example`, `examples`, `default`, `const`, `enum`, a saved response of a Postman collection, a default, fixed or enumeration value of XSD | none |
| free text: a description, a summary, an `x-` extension, a Postman script, XSD or WSDL documentation | `API_PROSE` |
| every other field | `API_FIELD` |

Every string, also a documentation value, loses a copy of a secret that was left out or masked
elsewhere in the input. Names, keys and pointers stay. Two walks do the work: the first learns the
values, so that a copy is found wherever it stands, and the second masks them. An input without a
secret needs the first walk only.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from hive.apispec import mask
from hive.apispec.model import Redaction, SourceDocument, SpecError
from hive.apispec.readers.refs import NAME_MAPS
from hive.apispec.readers.xmltree import Document, text_of

PROSE, FIELD, VALUE = "free text", "field", "documentation value"
_RULES: dict[str, mask.Rules | None] = {PROSE: mask.API_PROSE, FIELD: mask.API_FIELD, VALUE: None}
_DOCUMENTATION = frozenset({"example", "examples", "default", "const", "enum"})
_TEXTS = frozenset({"description", "summary"})
# Keys whose value points somewhere. It is never rewritten.
_POINTERS = frozenset({"$ref", "$id", "$schema", "$anchor", "operationRef"})


class Sweep:
    def __init__(self, copies: mask.Copies):
        self.copies = copies
        self.found: list[Redaction] = []
        self.file = ""
        self.learning = True
        # Documents of one corpus layout may share one schema set, and must go on sharing it.
        self._done: dict[tuple[bool, str, str, int], tuple[Any, Any]] = {}
        # A large input repeats the same strings many times. {(where, near, value): spans}
        self.spans: dict[tuple[str, str, str], list[mask.Span]] = {}
        self._copied: dict[str, list[mask.Span]] = {}

    def text(self, value: str, location: str, where: str, near: str = "") -> str:
        """`value` without its secrets. `near` is a key that says what the value is."""
        rules = _RULES[where]
        key = (where, near, value)
        spans = self.spans.get(key)
        if spans is None:
            spans = self.spans[key] = mask.find(value, rules, near) if rules else []
        if self.learning:
            if spans:
                self.copies.learn_spans(value, spans)
            return value
        copied = self._copied.get(value)
        if copied is None:  # the first walk has learned every value
            copied = self._copied[value] = self.copies.find(value)
        if copied:
            spans = mask.join(spans, copied)
        if not spans:
            return value
        masked = mask.apply(value, spans)
        self.found += [Redaction(self.file, location, s.label, s.detector) for s in spans]
        return masked

    def _once(self, walk: str, node: Any, where: str, make: Any) -> Any:
        key = (self.learning, walk, where, id(node))
        if key not in self._done:
            self._done[key] = (node, make())  # holding `node` keeps its id its own
        return self._done[key][1]

    def _rebuilt(self, node: Any, children: list[tuple[Any, Any]]) -> Any:
        """`node` with the new children, or `node` itself when none of them changed."""
        if all(old is new for old, (_, new) in zip(
                node.values() if isinstance(node, dict) else node, children, strict=True)):
            return node
        return dict(children) if isinstance(node, dict) else [new for _, new in children]

    def specification(self, node: Any, location: str, where: str = FIELD) -> Any:
        """A JSON or YAML specification, a schema file or the callouts of a plug-in."""
        if isinstance(node, str):
            return self.text(node, location, where)
        if not isinstance(node, dict | list):
            return node

        def make() -> Any:
            if isinstance(node, list):
                return self._rebuilt(node, [
                    (n, self.specification(v, f"{location}[{n}]", where))
                    for n, v in enumerate(node)])
            return self._rebuilt(node, [
                (k, self._member(str(k), v, f"{location}.{k}", where)) for k, v in node.items()])

        return self._once("specification", node, where, make)

    def _member(self, key: str, value: Any, location: str, where: str) -> Any:
        if key in _POINTERS:
            return value
        if where == VALUE:
            return self.specification(value, location, VALUE)
        if key in _DOCUMENTATION or (key.startswith("x-") and "example" in key.lower()):
            return self.specification(value, location, VALUE)
        if key in NAME_MAPS and isinstance(value, dict):  # its keys are names, not keywords
            return self._once("names", value, FIELD, lambda: self._rebuilt(value, [
                (name, self.specification(sub, f"{location}.{name}"))
                for name, sub in value.items()]))
        if key.startswith("x-") or (key in _TEXTS and isinstance(value, str)):
            return self.specification(value, location, PROSE)
        return self.specification(value, location, where)

    def postman(self, node: Any, location: str, where: str = FIELD, near: str = "") -> Any:
        """A collection, an environment or a globals file of Postman."""
        if isinstance(node, str):
            return self.text(node, location, where, near)
        if isinstance(node, list):
            return self._rebuilt(node, [
                (n, self.postman(v, f"{location}[{n}]", where, near)) for n, v in enumerate(node)])
        if not isinstance(node, dict):
            return node
        # An entry such as a header or a variable says in its key what its value is.
        named = str(node.get("key") or node.get("name") or "")
        children = []
        for key, value in node.items():
            inner = where
            if where != VALUE:
                if key == "response":  # a saved response is an example
                    inner = VALUE
                elif key in ("description", "exec"):
                    inner = PROSE
            children.append((key, self.postman(
                value, f"{location}.{key}", inner, named if key == "value" else str(key))))
        return self._rebuilt(node, children)

    def xml(self, data: bytes) -> bytes:
        """The documentation elements and the default, fixed and enumeration values of an XSD or
        WSDL file. Every other character stays."""
        def clean(value: str, line: int) -> str:
            where = PROSE if value.startswith("<") else VALUE
            return self.text(value, f"line {line}", where)

        try:
            whole = text_of(data)
            if not (mask.find(whole, mask.API_PROSE) or (not self.learning
                                                         and self.copies.find(whole))):
                return data
            cleaned = Document(data).cleaned(clean)
        except SpecError:
            return data  # the readers report it
        return data if self.learning else cleaned

    def document(self, document: SourceDocument) -> Any:
        self.file = document.name
        if isinstance(document.content, bytes):
            return self.xml(document.content)
        if document.format.startswith("postman"):
            return self.postman(document.content, "$")
        return self.specification(document.content, "$")


def sweep(documents: Sequence[SourceDocument], others: Mapping[str, Any],
          copies: mask.Copies) -> tuple[list[Any], dict[str, Any], list[Redaction]]:
    """(the content of each document, the other files, what was masked)."""
    swept = Sweep(copies)

    def walk() -> tuple[list[Any], dict[str, Any]]:
        contents = [swept.document(d) for d in documents]
        rest = {}
        for name, value in sorted(others.items()):
            swept.file = name
            rest[name] = swept.specification(value, "$")
        return contents, rest

    contents, rest = walk()
    if copies.values or any(swept.spans.values()):  # else there is nothing to mask
        swept.learning = False
        contents, rest = walk()
    return contents, rest, swept.found
