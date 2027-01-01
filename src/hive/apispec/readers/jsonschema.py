"""Schemas in JSON form: the types, field rows and example bodies of OpenAPI and JSON Schema."""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from hive.apispec.model import Block, Row, SchemaKey, SpecError, Table, TypeText

FIELD_COLUMNS = ("Field", "Type", "Required", "Constraints", "Description")
BODY_BUDGET = 6000  # the most nodes one expanded example body holds
MAX_DEPTH = 12
_CONSTRAINTS = (
    "maxLength", "minLength", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum",
    "multipleOf", "pattern", "default", "const", "maxItems", "minItems",
)
_FLAGS = ("readOnly", "writeOnly", "deprecated", "nullable", "uniqueItems")
_COMBINATORS = ("allOf", "oneOf", "anyOf")

# (file, ref) -> (schema key or None, target file, target value)
Resolve = Callable[[str, str], tuple["SchemaKey | None", str, Any]]


def dump(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False)


def _joined(parts: list[TypeText], separator: str) -> TypeText:
    out: list[str | SchemaKey] = []
    for number, part in enumerate(parts):
        if number:
            out.append(separator)
        out.extend(part)
    return tuple(out)


class Schemas:
    def __init__(self, resolve: Resolve):
        self.resolve = resolve

    def type_text(self, file: str, schema: Any) -> TypeText:
        if schema is True or schema == {}:
            return ("any",)
        if schema is False:
            return ("nothing",)
        if not isinstance(schema, dict):
            return ("any",)
        if isinstance(schema.get("$ref"), str):
            key, _, _ = self.resolve(file, schema["$ref"])
            return (key,) if key else (schema["$ref"],)
        for word in _COMBINATORS:
            if isinstance(schema.get(word), list) and schema[word]:
                inner = _joined([self.type_text(file, part) for part in schema[word]], ", ")
                return (f"{word} of ", *inner)
        kind = schema.get("type")
        if kind == "array":
            return ("array of ", *self.type_text(file, schema.get("items", {})))
        extra = schema.get("additionalProperties")
        if kind == "object" or "properties" in schema or "additionalProperties" in schema:
            if schema.get("properties"):
                return ("object",)
            if isinstance(extra, dict) and extra:
                return ("map of string to ", *self.type_text(file, extra))
            return ("map (any value)",)
        if isinstance(kind, list):
            kind = " or ".join(str(k) for k in kind)
        base = str(kind or "any")
        fmt = schema.get("format")
        return (f"{base} ({fmt})" if fmt else base,)

    @staticmethod
    def constraints(schema: Any) -> str:
        if not isinstance(schema, dict):
            return ""
        parts = [word for word in _FLAGS if schema.get(word) is True]
        parts += [f"{word}: {json.dumps(schema[word], ensure_ascii=False)}"
                  for word in _CONSTRAINTS if word in schema]
        for label, holder in (("enum", schema), ("items enum", schema.get("items")),
                              ("values enum", schema.get("additionalProperties"))):
            if isinstance(holder, dict) and isinstance(holder.get("enum"), list):
                listed = ", ".join(json.dumps(v, ensure_ascii=False) for v in holder["enum"])
                parts.append(f"{label}: {listed}")
        for word in ("example", "examples"):
            if word in schema:
                parts.append(f"{word}: {json.dumps(schema[word], ensure_ascii=False)}")
        return "; ".join(parts)

    def field_rows(self, file: str, schema: Any, prefix: str = "", depth: int = 0) -> list[Row]:
        """One row for each property, with inline objects, array items and the inline members
        of a combinator under dotted names. A referenced schema has its own record."""
        if not isinstance(schema, dict) or "$ref" in schema or depth > MAX_DEPTH:
            return []
        rows: list[Row] = []
        required = schema.get("required")
        required = set(required) if isinstance(required, list) else set()
        properties = schema.get("properties")
        for name, sub in (properties or {}).items() if isinstance(properties, dict) else []:
            described = sub.get("description", "") if isinstance(sub, dict) else ""
            rows.append(Row((prefix + name, self.type_text(file, sub),
                             "yes" if name in required else "no", self.constraints(sub),
                             str(described))))
            rows += self.field_rows(file, sub, f"{prefix}{name}.", depth + 1)
        items = schema.get("items")
        if isinstance(items, dict):
            marked = f"{prefix[:-1]}[]." if prefix else "[]."
            rows += self.field_rows(file, items, marked, depth + 1)
        extra = schema.get("additionalProperties")
        if isinstance(extra, dict):
            rows += self.field_rows(file, extra, f"{prefix}<key>.", depth + 1)
        for word in _COMBINATORS:
            for part in schema.get(word) or []:
                rows += self.field_rows(file, part, prefix, depth + 1)
        return rows

    def field_table(self, file: str, schema: Any, title: str = "Fields") -> Table | None:
        rows = self.field_rows(file, schema)
        return Table(title, FIELD_COLUMNS, rows) if rows else None

    def says_nothing(self, file: str, schema: Any, seen: frozenset[str] = frozenset()) -> bool:
        """True when a schema gives no information about a body: a free map."""
        if schema is None or schema is True or schema == {}:
            return True
        if not isinstance(schema, dict):
            return False
        ref = schema.get("$ref")
        if isinstance(ref, str):
            _, target, value = self.resolve(file, ref)
            mark = f"{target}#{ref}"
            return mark not in seen and self.says_nothing(target, value, seen | {mark})
        if schema.get("properties") or any(schema.get(w) for w in _COMBINATORS):
            return False
        if schema.get("type") not in (None, "object") or "items" in schema or "enum" in schema:
            return False
        extra = schema.get("additionalProperties")
        return not (isinstance(extra, dict) and extra)

    def example(self, file: str, schema: Any, mode: str) -> Any:
        """A typed template of a body: every field, references expanded, cycles marked.

        `mode` is `request` (no readOnly field) or `response` (no writeOnly field).
        """
        return _Example(self, mode).node(file, schema, (), 0)

    def example_blocks(self, file: str, schema: Any) -> list[Block]:
        if self.says_nothing(file, schema):
            return []
        try:
            response = self.example(file, schema, "response")
            request = self.example(file, schema, "request")
        except SpecError:
            return []
        if not isinstance(response, dict | list):
            return []
        if request == response:
            return [Block("Example body", "json", dump(response))]
        return [Block("Example body (response)", "json", dump(response)),
                Block("Example body (request, writable fields)", "json", dump(request))]


def _scalar(schema: dict[str, Any]) -> Any:
    if isinstance(schema.get("enum"), list) and schema["enum"]:
        return schema["enum"][0]
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next((k for k in kind if k != "null"), None)
    if kind == "string":
        placeholder = {"date-time": "2015-10-28T10:15:30", "date": "2015-10-28",
                       "byte": "base64"}.get(str(schema.get("format")))
        if placeholder:
            return placeholder
        example = schema.get("example")
        return example if isinstance(example, str) and example else "string"
    return {"integer": 0, "number": 0.0, "boolean": False}.get(str(kind))


class _Example:
    def __init__(self, schemas: Schemas, mode: str):
        self.schemas, self.mode, self.nodes = schemas, mode, 0

    def node(self, file: str, schema: Any, stack: tuple[str, ...], depth: int) -> Any:
        self.nodes += 1
        if not isinstance(schema, dict):
            return "any"
        ref = schema.get("$ref")
        if isinstance(ref, str):
            key, target, value = self.schemas.resolve(file, ref)
            name = ref.rsplit("/", 1)[-1] or ref
            mark = f"{key.scope}#{key.pointer}" if key else f"{target}#{ref}"
            if mark in stack:
                return f"<recursive: {name}>"
            if self.nodes > BODY_BUDGET or depth > MAX_DEPTH:
                return f"<see schema record: {name}>"
            return self.node(target, value, (*stack, mark), depth + 1)
        if self.nodes > BODY_BUDGET or depth > MAX_DEPTH:
            return "<see the source below>"
        if isinstance(schema.get("allOf"), list):
            merged: dict[str, Any] = {}
            for part in [*schema["allOf"], {k: v for k, v in schema.items() if k != "allOf"}]:
                value = self.node(file, part, stack, depth + 1)
                if isinstance(value, dict):
                    merged.update({k: v for k, v in value.items() if k != "<key>"})
            return merged or {"<key>": "any"}
        for word in ("oneOf", "anyOf"):
            if isinstance(schema.get(word), list) and schema[word] \
                    and not schema.get("properties"):
                return self.node(file, schema[word][0], stack, depth + 1)
        kind = schema.get("type")
        if kind == "array" or "items" in schema:
            return [self.node(file, schema.get("items", {}), stack, depth + 1)]
        properties = schema.get("properties")
        if kind == "object" or properties or "additionalProperties" in schema:
            if isinstance(properties, dict) and properties:
                skip = "readOnly" if self.mode == "request" else "writeOnly"
                return {name: self.node(file, sub, stack, depth + 1)
                        for name, sub in properties.items()
                        if not (isinstance(sub, dict) and sub.get(skip) is True)}
            extra = schema.get("additionalProperties")
            if isinstance(extra, dict) and extra:
                return {"<key>": self.node(file, extra, stack, depth + 1)}
            return {"<key>": "any"}
        return _scalar(schema)
