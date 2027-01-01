"""`$ref` resolution inside the input: same file, a relative file, or a declared `$id`.

Nothing is fetched. A reference that leaves the input is unresolved, and an unresolved
reference fails the run: acquisition of specifications is not the engine's job. So does a
relative reference inside an embedded `$id` resource, which is not read.
"""
from __future__ import annotations

import posixpath
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from typing import Any
from urllib.parse import unquote, urldefrag, urljoin, urlsplit

from hive.apispec.model import SpecError

# Keys whose value is data. A `$ref` inside it is an example, not a reference.
_LITERAL = frozenset({"example", "default", "const", "enum", "value"})
# Keys whose value is a map from names to objects: a property may well be called `default`.
NAME_MAPS = frozenset({
    "properties", "patternProperties", "$defs", "definitions", "dependentSchemas", "schemas",
    "responses", "parameters", "requestBodies", "headers", "content", "paths", "webhooks",
    "callbacks", "links", "pathItems", "securitySchemes", "examples", "mapping", "encoding",
    "variables", "additionalOperations",
})
# Keys under which a schema starts.
_SCHEMA_KEYS = frozenset({"schema", "itemSchema"})


def _children(node: dict[str, Any], names: bool) -> Iterator[tuple[str, Any, bool]]:
    """(key, value, are the keys of the value names) of what below `node` is not data.

    `names` says that the keys of `node` are names.
    """
    for key, value in node.items():
        if names:
            yield key, value, False
        elif not (key in _LITERAL or key.startswith("x-")
                  or (key == "examples" and isinstance(value, list))):
            yield key, value, key in NAME_MAPS and isinstance(value, dict)


def walk_refs(node: Any, schema: bool = False, names: bool = False,
              parent: str = "") -> Iterator[tuple[str, bool]]:
    """Every (`$ref`, is it in a schema) below `node`.

    `names` says that the keys of `node` are names, and `parent` is the key that led here.
    """
    if isinstance(node, list):
        for item in node:
            yield from walk_refs(item, schema)
        return
    if not isinstance(node, dict):
        return
    for key, value, named in _children(node, names):
        if names:
            yield from walk_refs(value, schema or parent in {"schemas", "$defs", "definitions"})
        elif key == "$ref" and isinstance(value, str):
            yield value, schema
        else:
            yield from walk_refs(value, schema or key in _SCHEMA_KEYS, names=named, parent=key)


def document_refs(documents: Iterable[tuple[str, str, Any]]) -> Iterator[tuple[str, str, bool]]:
    """(file, `$ref`, in a schema) of every (file, format, content).

    Documents that share one schema set object have its references read once.
    """
    seen: set[int] = set()
    for name, kind, content in documents:
        if kind == "json-schema":
            yield from ((name, ref, inside) for ref, inside in walk_refs(content, schema=True))
            continue
        components = content.get("components")
        schemas = components.get("schemas") if isinstance(components, dict) else None
        if isinstance(components, dict) and isinstance(schemas, dict):
            content = {**content, "components": {
                k: v for k, v in components.items() if k != "schemas"}}
            if id(schemas) not in seen:
                seen.add(id(schemas))
                yield from ((name, ref, inside) for ref, inside in
                            walk_refs({"components": {"schemas": schemas}}))
        yield from ((name, ref, inside) for ref, inside in walk_refs(content))


def tokens(pointer: str) -> list[str]:
    if not pointer:
        return []
    return [t.replace("~1", "/").replace("~0", "~") for t in pointer[1:].split("/")]


def join_pointer(*parts: str) -> str:
    return "".join("/" + p.replace("~", "~0").replace("/", "~1") for p in parts)


def at(value: Any, pointer: str) -> Any:
    for token in tokens(pointer):
        if isinstance(value, dict) and token in value:
            value = value[token]
        elif isinstance(value, list) and token.isdigit() and int(token) < len(value):
            value = value[int(token)]
        else:
            raise SpecError(f"nothing at pointer {pointer!r}")
    return value


@contextmanager
def _uri(key: str, value: str) -> Iterator[None]:
    """A URI that cannot be read is an error of the specification, and the error names it."""
    try:
        yield
    except ValueError as error:
        raise SpecError(f"{key} {value!r} cannot be read as a URI: {error}") from error


class Files:
    """The parsed files of the input, by name."""

    def __init__(self, values: Mapping[str, Any]):
        self.values = dict(values)
        self.ids: dict[str, tuple[str, str]] = {}
        # (file, pointer of the `$id` resource or "" for the file, anchor) -> pointer
        self.anchors: dict[tuple[str, str, str], str] = {}
        # (file, relative `$ref` written in an embedded resource) -> pointer of that resource
        self.embedded: dict[tuple[str, str], str] = {}
        # Documents of one corpus layout may share one schema set: it is indexed once.
        self._indexed: set[int] = set()
        self.unreadable: list[str] = []
        for name, value in self.values.items():
            try:
                self._index(name, value, "", "")
            except SpecError as error:
                self.unreadable.append(f"{name}: {error}")

    def _index(self, name: str, node: Any, pointer: str, base: str, resource: str = "",
               names: bool = False) -> None:
        if isinstance(node, list):
            for number, item in enumerate(node):
                self._index(name, item, f"{pointer}/{number}", base, resource)
            return
        if not isinstance(node, dict) or id(node) in self._indexed:
            return
        self._indexed.add(id(node))
        if not names:
            declared = node.get("$id")
            if isinstance(declared, str):
                with _uri("$id", declared):
                    base = urljoin(base, declared)
                    self.ids.setdefault(urldefrag(base)[0], (name, pointer))
                    if urldefrag(declared)[0]:
                        resource = pointer
            anchor = node.get("$anchor")
            if isinstance(anchor, str):
                self.anchors.setdefault((name, resource, anchor), pointer)
            ref = node.get("$ref")
            if resource and isinstance(ref, str):
                with _uri("$ref", ref):
                    if not urlsplit(ref).scheme:
                        self.embedded.setdefault((name, ref), resource)
        for key, value, named in _children(node, names):
            self._index(name, value, pointer + join_pointer(key), base, resource, named)

    def resolve(self, name: str, ref: str) -> tuple[str, str]:
        """(file, pointer) that `ref`, written in `name`, points to. Raises when nothing does."""
        if (name, ref) in self.embedded:
            raise SpecError(f"$ref {ref!r} is relative and stands in the embedded `$id` resource "
                            f"at {self.embedded[(name, ref)]!r}, which is not read: refer by an "
                            "absolute URI, or put the resource in its own file")
        with _uri("$ref", ref):
            location, fragment = urldefrag(ref)
        fragment = unquote(fragment)
        target, prefix = name, ""
        if location:
            root = self.values.get(name)
            declared = root.get("$id") if isinstance(root, dict) else None
            base = declared if isinstance(declared, str) else ""
            with _uri("$ref", ref):
                absolute = urldefrag(urljoin(base, location))[0]
            if absolute in self.ids:
                target, prefix = self.ids[absolute]
            elif "://" in location:
                raise SpecError(f"$ref {ref!r} leaves the input: put the referenced file in "
                                "the folder and refer to it by a relative path")
            else:
                target = posixpath.normpath(
                    posixpath.join(posixpath.dirname(name), unquote(location)))
                if target not in self.values:
                    raise SpecError(f"$ref {ref!r}: no file {target!r} in the input")
        if fragment and not fragment.startswith("/"):
            if (target, prefix, fragment) not in self.anchors:
                raise SpecError(f"$ref {ref!r}: no $anchor {fragment!r} in {target}")
            return target, self.anchors[(target, prefix, fragment)]
        pointer = prefix + fragment
        try:
            at(self.values[target], pointer)
        except SpecError as error:
            raise SpecError(f"$ref {ref!r} does not resolve: {error}") from error
        return target, pointer
