"""The neutral model that every reader produces and the renderer consumes.

A reader does all the interpretation of its format. The renderer knows no format, so a new
format needs a reader and nothing else.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# The formats a specification document can have. `callouts` has no file form of its own: a
# corpus plug-in uses it to hand over extension points that no standard format describes.
FORMATS = ("openapi", "json-schema", "xsd", "wsdl", "postman", "postman-environment",
           "callouts")

DOCUMENTED, UNDOCUMENTED, NO_BODY = "documented", "undocumented", "none"


class SpecError(ValueError):
    """A specification, or one part of it, that cannot be read completely."""


@dataclass(frozen=True)
class SourceDocument:
    """One specification as its reader receives it.

    `content` is the parsed JSON or YAML value for `openapi`, `json-schema`, `postman`,
    `postman-environment` and `callouts`, and the raw bytes for `xsd` and `wsdl`. `group` is the namespace of its
    modules and schemas. `module`, when set, takes every operation of the document.
    """

    name: str
    format: str
    content: Any
    group: str
    module: str | None = None
    module_title: str | None = None


@dataclass(frozen=True)
class SchemaKey:
    """One schema of one schema set. `scope` names the set, `pointer` the place in it."""

    scope: str
    pointer: str


# A type as text with links: plain strings and the schemas they name, in order.
TypeText = tuple["str | SchemaKey", ...]


@dataclass(frozen=True)
class Row:
    """One parameter, field or response line."""

    cells: tuple[str | TypeText, ...]


@dataclass
class Table:
    title: str
    columns: tuple[str, ...]
    rows: list[Row] = field(default_factory=list)


@dataclass
class Block:
    """A fenced block: `language` is the fence info string."""

    title: str
    language: str
    text: str


@dataclass
class Operation:
    group: str
    module: str
    method: str
    path: str
    operation_id: str
    summary: str
    description: str
    tags: list[str]
    deprecated: bool
    request_body: str
    notes: list[str]
    tables: list[Table]
    blocks: list[Block]
    source: Any
    source_language: str
    refs: list[SchemaKey]
    gaps: list[str]
    file: str


@dataclass
class Module:
    group: str
    name: str
    title: str
    description: str
    files: list[str]
    operations: list[Operation] = field(default_factory=list)
    source: Any = None


@dataclass
class Schema:
    key: SchemaKey
    group: str
    name: str
    type_label: str
    description: str
    tables: list[Table]
    blocks: list[Block]
    source: Any
    source_language: str
    refs: list[SchemaKey]
    file: str
    context: list[str | TypeText] = field(default_factory=list)
    # Built after every schema is known, because an example body expands what it refers to.
    examples: Callable[[], list[Block]] | None = None


@dataclass
class Callout:
    group: str
    callout_id: str
    kind: str
    description: str
    tables: list[Table]
    blocks: list[Block]
    source: Any
    refs: list[SchemaKey]
    file: str


@dataclass
class Spec:
    """What a document says outside its operations, schemas and callouts."""

    group: str
    title: str
    description: str
    source: Any
    source_language: str
    file: str
    context: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Redaction:
    """One value that was left out: where, under which label and by which detector. Never the
    value."""

    file: str
    location: str
    label: str = ""
    detector: str = ""


@dataclass
class Parsed:
    """Everything the readers made of the input."""

    modules: dict[tuple[str, str], Module] = field(default_factory=dict)
    schemas: dict[SchemaKey, Schema] = field(default_factory=dict)
    callouts: list[Callout] = field(default_factory=list)
    specs: list[Spec] = field(default_factory=list)
    redactions: list[Redaction] = field(default_factory=list)
    unparsed: list[str] = field(default_factory=list)
    # The values left out of the input, as `mask.Copies`: in memory only.
    copies: Any = None

    def operations(self) -> list[Operation]:
        return [op for key in sorted(self.modules) for op in self.modules[key].operations]

    def module(self, group: str, name: str, title: str, description: str, file: str,
               source: Any = None) -> Module:
        found = self.modules.get((group, name))
        if found is None:
            found = self.modules[(group, name)] = Module(group, name, title, description, [],
                                                         source=source)
        if file not in found.files:
            found.files.append(file)
        return found

    def add_schema(self, schema: Schema) -> None:
        if schema.key in self.schemas:
            raise SpecError(f"{schema.file}: schema {schema.key.pointer} occurs twice in one set")
        self.schemas[schema.key] = schema
