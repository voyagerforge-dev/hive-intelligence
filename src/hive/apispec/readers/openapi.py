"""OpenAPI 3.x and JSON Schema documents.

One reader serves all of them together, because a `$ref` may name another file of the input.
Every path item key, operation, schema and `$ref` is either read or reported as unparsed.
"""
from __future__ import annotations

import hashlib
import json
from collections import deque
from typing import Any

from hive.apispec.load import group_name
from hive.apispec.model import (
    DOCUMENTED,
    NO_BODY,
    UNDOCUMENTED,
    Block,
    Callout,
    Operation,
    Parsed,
    Row,
    Schema,
    SchemaKey,
    SourceDocument,
    Spec,
    SpecError,
    Table,
)
from hive.apispec.readers.jsonschema import Schemas, dump
from hive.apispec.readers.refs import (
    Files,
    at,
    document_refs,
    join_pointer,
    tokens,
    walk_refs,
)

METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace", "query")
_PATH_ITEM_KEYS = frozenset({"$ref", "summary", "description", "servers", "parameters",
                             "additionalOperations"})
_SCHEMA_HOLDERS = (("components", "schemas"), ("definitions",), ("$defs",))
UNTAGGED = "untagged"
_WRONG_SHAPE = (SpecError, AttributeError, TypeError, KeyError, ValueError)


class Reader:
    def __init__(self, parsed: Parsed, documents: list[SourceDocument],
                 others: dict[str, Any]):
        self.parsed = parsed
        self.documents = {d.name: d for d in documents}
        self.files = Files({**others, **{d.name: d.content for d in documents}})
        parsed.unparsed += self.files.unreadable
        self.schemas = Schemas(self.resolve_schema)
        self.scopes: dict[str, str] = {}
        self._sets: dict[tuple[str, str], str] = {}
        self._with_set: set[str] = set()  # groups that have a schema set
        self._digests: dict[int, str] = {}
        self._groups = {d.group.lower() for d in documents}
        self._fragment_groups: dict[str, str] = {}
        self._pending: deque[tuple[SchemaKey, str, str, str, str]] = deque()
        self._known: set[SchemaKey] = set()
        self._external: dict[str, dict[str, Any]] = {}

    # -- schema identity ---------------------------------------------------------------------

    def _digest(self, schemas: Any) -> str:
        found = self._digests.get(id(schemas))
        if found is None:
            canonical = json.dumps(schemas, sort_keys=True)
            found = self._digests[id(schemas)] = hashlib.sha256(canonical.encode()).hexdigest()
        return found

    def register(self, document: SourceDocument) -> None:
        """Give a document its schema set, and queue every schema the document declares."""
        name, content = document.name, document.content
        if document.format == "openapi":
            components = content.get("components") or {}
            declared = components.get("schemas") if isinstance(components, dict) else None
            if declared is None:
                declared = {}
            if not isinstance(components, dict) or not isinstance(declared, dict):
                raise SpecError(f"{name}: components.schemas is not a map")
            digest = self._digest(declared)
            scope = self._sets.get((document.group, digest))
            if scope is None:
                taken = document.group in self._with_set
                scope = f"{document.group}~{digest[:8]}" if taken else document.group
                self._sets[(document.group, digest)] = scope
                self._with_set.add(document.group)
            self.scopes[name] = scope
            for schema in declared:
                self._queue(SchemaKey(scope, join_pointer("components", "schemas", schema)),
                            name, join_pointer("components", "schemas", schema), schema,
                            document.group)
            return
        if not isinstance(content, dict):
            raise SpecError(f"{name}: a JSON Schema document must be an object")
        held: dict[str, dict[str, Any]] = {}
        for holder in ("$defs", "definitions"):
            declared = content.get(holder)
            if declared is None:
                declared = {}
            if not isinstance(declared, dict):
                raise SpecError(f"{name}: {holder} is not a map")
            held[holder] = declared
        self.scopes[name] = document.group
        title = content.get("title")
        self._queue(SchemaKey(document.group, ""), name, "",
                    title if isinstance(title, str) and title else document.group, document.group)
        for holder, declared in held.items():
            for schema in declared:
                pointer = join_pointer(holder, schema)
                self._queue(SchemaKey(document.group, pointer), name, pointer, schema,
                            document.group)

    def _queue(self, key: SchemaKey, file: str, pointer: str, name: str, group: str) -> None:
        if key not in self._known:
            self._known.add(key)
            self._pending.append((key, file, pointer, name, group))

    def _key(self, file: str, pointer: str) -> SchemaKey | None:
        """The schema record that holds `pointer` of `file`, or None for an inline schema."""
        parts = tokens(pointer)
        document = self.documents.get(file)
        if document is not None and file not in self.scopes:
            return None
        if document is not None and document.format == "openapi":
            if parts[:2] == ["components", "schemas"] and len(parts) > 2:
                return SchemaKey(self.scopes[file], join_pointer(*parts[:3]))
            return None
        if document is not None:
            if parts[:1] in (["$defs"], ["definitions"]) and len(parts) > 1:
                return SchemaKey(self.scopes[file], join_pointer(*parts[:2]))
            return SchemaKey(self.scopes[file], "")
        # A file that is not a specification itself: what is referred to becomes a schema.
        named = parts
        for holder in _SCHEMA_HOLDERS:
            if tuple(parts[:len(holder)]) == holder and len(parts) > len(holder):
                named = parts[:len(holder) + 1]
        group = self._fragment_groups.get(file)
        if group is None:
            group = self._fragment_groups[file] = group_name(file, self._groups)
        canonical = join_pointer(*named)
        key = SchemaKey(f"file:{file}", canonical)
        self._queue(key, file, canonical, named[-1] if named else group, group)
        return key

    def resolve_schema(self, file: str, ref: str) -> tuple[SchemaKey | None, str, Any]:
        target, pointer = self.files.resolve(file, ref)
        return self._key(target, pointer), target, at(self.files.values[target], pointer)

    def deref(self, file: str, node: Any, spec_file: str | None = None) -> tuple[str, Any]:
        """Follow a `$ref` of a non-schema object (parameter, response, path item ...)."""
        seen: set[tuple[str, str]] = set()
        while isinstance(node, dict) and isinstance(node.get("$ref"), str):
            target, pointer = self.files.resolve(file, node["$ref"])
            if (target, pointer) in seen:
                raise SpecError(f"$ref {node['$ref']!r} is circular")
            seen.add((target, pointer))
            file, node = target, at(self.files.values[target], pointer)
            if spec_file and target != spec_file:
                self._external.setdefault(spec_file, {})[f"{target}#{pointer}"] = node
        return file, node

    def _references(self, file: str, node: Any, spec_file: str,
                    seen: set[tuple[str, str]]) -> list[SchemaKey]:
        """The schemas `node` names, also through the shared objects it refers to."""
        found: list[SchemaKey] = []
        for ref, in_schema in walk_refs(node):
            target, pointer = self.files.resolve(file, ref)
            value = at(self.files.values[target], pointer)
            if in_schema:
                key = self._key(target, pointer)
                if key:
                    found.append(key)
                    continue
            elif target != spec_file:
                self._external.setdefault(spec_file, {})[f"{target}#{pointer}"] = value
            if (target, pointer) not in seen:
                seen.add((target, pointer))
                found += self._references(target, value, spec_file, seen)
        return found

    # -- operations --------------------------------------------------------------------------

    def path_item(self, file: str, node: Any, where: str,
                  spec_file: str) -> tuple[str, dict[str, Any], list[tuple[str, Any]]]:
        """(file, shared fields, [(method, operation)]) of one path item."""
        if not isinstance(node, dict):
            raise SpecError(f"{where}: the path item is not an object")
        if "$ref" in node:
            siblings = {k: v for k, v in node.items() if k != "$ref"}
            file, resolved = self.deref(file, {"$ref": node["$ref"]}, spec_file)
            if not isinstance(resolved, dict):
                raise SpecError(f"{where}: the referenced path item is not an object")
            node = {**resolved, **siblings}
        operations: list[tuple[str, Any]] = []
        shared: dict[str, Any] = {}
        for key, value in node.items():
            if key in METHODS:
                operations.append((key, value))
            elif key == "additionalOperations" and isinstance(value, dict):
                operations.extend(value.items())
            elif key in _PATH_ITEM_KEYS or key.startswith("x-"):
                shared[key] = value
            else:
                raise SpecError(f"{where}: unknown path item key {key!r}")
        for method, operation in operations:
            if not isinstance(operation, dict):
                raise SpecError(f"{where}: the {method} operation is not an object")
        return file, shared, operations

    def parameters(self, file: str, shared: dict[str, Any], operation: dict[str, Any],
                   where: str, spec_file: str) -> list[tuple[str, dict[str, Any]]]:
        merged: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
        for holder in (shared, operation):
            listed = holder.get("parameters", [])
            if not isinstance(listed, list):
                raise SpecError(f"{where}: parameters is not a list")
            for raw in listed:
                target, value = self.deref(file, raw, spec_file)
                if not isinstance(value, dict) or not isinstance(value.get("name"), str) \
                        or not isinstance(value.get("in"), str):
                    raise SpecError(f"{where}: a parameter has no name or location")
                merged[(value["name"], value["in"])] = (target, value)
        return list(merged.values())

    def _content(self, file: str, node: Any, where: str) -> list[tuple[str, Any]]:
        content = node.get("content")
        if content is None:
            return []
        if not isinstance(content, dict) or not all(isinstance(v, dict) for v in content.values()):
            raise SpecError(f"{where}: content is not a map of media types")
        return [(media, value.get("schema", value.get("itemSchema")))
                for media, value in content.items()]

    def _request(self, file: str, operation: dict[str, Any], where: str,
                 spec_file: str) -> tuple[str, list[str], list[Table]]:
        raw = operation.get("requestBody")
        if raw is None:
            return NO_BODY, [], []
        file, body = self.deref(file, raw, spec_file)
        if not isinstance(body, dict):
            raise SpecError(f"{where}: requestBody is not an object")
        content = self._content(file, body, where)
        informative = [(m, s) for m, s in content if not self.schemas.says_nothing(file, s)]
        label = DOCUMENTED if informative else UNDOCUMENTED
        shown = "documented" if informative else "no fields documented"
        need = "required" if body.get("required") else "optional"
        notes = [f"Request body: {shown}, {need}."]
        if body.get("description"):
            notes.append(str(body["description"]))
        tables = [Table("Request body", ("Content type", "Schema"), [
            Row((media, self.schemas.type_text(file, schema))) for media, schema in content])]
        if informative:
            table = self.schemas.field_table(file, informative[0][1], "Request body fields")
            if table:
                tables.append(table)
        return label, notes, tables

    def _responses(self, file: str, operation: dict[str, Any], where: str,
                   spec_file: str) -> tuple[Table, bool]:
        responses = operation.get("responses", {})
        if not isinstance(responses, dict):
            raise SpecError(f"{where}: responses is not a map")
        rows, described = [], False
        for code, raw in responses.items():
            if code.startswith("x-"):
                continue
            target, response = self.deref(file, raw, spec_file)
            if not isinstance(response, dict):
                raise SpecError(f"{where}: response {code} is not an object")
            content = self._content(target, response, where) or [("", None)]
            for media, schema in content:
                described = described or not self.schemas.says_nothing(target, schema)
                kind = self.schemas.type_text(target, schema) if schema is not None else ("",)
                rows.append(Row((code, str(response.get("description", "")), media, kind)))
        return Table("Responses", ("Code", "Description", "Content type", "Schema"), rows), described

    def operation(self, document: SourceDocument, path: str, method: str, file: str,
                  shared: dict[str, Any], operation: dict[str, Any]) -> Operation:
        where = f"{document.name}: {method.upper()} {path}"
        spec_file = document.name
        tags = operation.get("tags", [])
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise SpecError(f"{where}: tags is not a list of names")
        parameters = self.parameters(file, shared, operation, where, spec_file)
        rows = []
        for target, value in parameters:
            schema = value.get("schema")
            if schema is None:
                content = self._content(target, value, where)
                schema = content[0][1] if content else None
            rows.append(Row((value["name"], value["in"], "yes" if value.get("required") else "no",
                             self.schemas.type_text(target, schema) if schema is not None else ("",),
                             self.schemas.constraints(schema),
                             str(value.get("description", "")))))
        tables = []
        if rows:
            tables.append(Table(
                "Parameters", ("Name", "In", "Required", "Type", "Constraints", "Description"),
                rows))
        body, notes, body_tables = self._request(file, operation, where, spec_file)
        responses, described = self._responses(file, operation, where, spec_file)
        tables += body_tables + [responses]
        plain = {k: v for k, v in operation.items() if k != "callbacks"}
        refs = self._references(file, [plain, shared], spec_file, set())
        gaps = []
        if not operation.get("summary") and not operation.get("description"):
            gaps.append("no-description")
        if body == UNDOCUMENTED:
            gaps.append("request-body-without-fields")
        if not described:
            gaps.append("response-without-schema")
        text = json.dumps(operation)
        if '"example"' not in text and '"examples"' not in text:
            gaps.append("no-example")
        return Operation(
            group=document.group,
            module=document.module or (tags[0] if tags else UNTAGGED),
            method=method.upper(), path=path,
            operation_id=str(operation.get("operationId", "")),
            summary=str(operation.get("summary", "")),
            description=str(operation.get("description", "")),
            tags=tags, deprecated=operation.get("deprecated") is True, request_body=body,
            notes=notes, tables=tables, blocks=[],
            source={"method": method, "path": path, "path_item": shared, "operation": operation},
            source_language="json", refs=list(dict.fromkeys(refs)), gaps=gaps, file=document.name)

    # -- callouts ----------------------------------------------------------------------------

    def callout(self, document: SourceDocument, callout_id: str, kind: str, source: Any,
                items: list[tuple[str, Any]]) -> Callout:
        """A webhook or a callback: operations that the API calls on its caller."""
        rows: list[Row] = []
        refs: list[SchemaKey] = []
        tables: list[Table] = []
        description = ""
        for expression, raw in items:
            where = f"{document.name}: {kind} {callout_id}"
            file, shared, operations = self.path_item(document.name, raw, where, document.name)
            description = description or str(shared.get("summary") or "")
            for method, operation in operations:
                label = f"{method.upper()} {expression}".strip()
                description = description or str(
                    operation.get("summary") or operation.get("description") or "")
                body, _, body_tables = self._request(file, operation, where, document.name)
                responses, _ = self._responses(file, operation, where, document.name)
                rows.append(Row((label, str(operation.get("summary", "")), body)))
                for table in [*body_tables, responses]:
                    table.title = f"{table.title} of {label}"
                    tables.append(table)
                refs += self._references(file, [operation, shared], document.name, set())
        return Callout(
            group=document.group, callout_id=callout_id, kind=kind, description=description,
            tables=[Table("Calls", ("Call", "Summary", "Request body"), rows), *tables],
            blocks=[], source=source, refs=list(dict.fromkeys(refs)), file=document.name)

    def _callbacks(self, document: SourceDocument, operation: Operation,
                   raw: dict[str, Any]) -> None:
        callbacks = raw.get("callbacks", {})
        if not isinstance(callbacks, dict):
            raise SpecError(f"{document.name}: callbacks is not a map")
        owner = operation.operation_id or f"{operation.method} {operation.path}"
        for name, node in callbacks.items():
            _, resolved = self.deref(document.name, node, document.name)
            if not isinstance(resolved, dict):
                raise SpecError(f"{document.name}: callback {name} is not an object")
            self.parsed.callouts.append(self.callout(
                document, f"{owner}.{name}", "callback",
                {"operation": owner, "name": name, "callback": node},
                [(k, v) for k, v in resolved.items() if not k.startswith("x-")]))

    # -- documents ---------------------------------------------------------------------------

    def _unparsed(self, document: SourceDocument, error: Exception) -> None:
        message = str(error)
        if not message.startswith(document.name):
            message = f"{document.name}: {message}"
        self.parsed.unparsed.append(message)

    def read_openapi(self, document: SourceDocument) -> None:
        content = document.content
        paths = content.get("paths", {})
        webhooks = content.get("webhooks", {})
        if not isinstance(paths, dict) or not isinstance(webhooks, dict):
            raise SpecError("paths and webhooks must be maps")
        tags = {t["name"]: t for t in content.get("tags") or []
                if isinstance(t, dict) and isinstance(t.get("name"), str)}
        used: set[str] = set()
        extensions: dict[str, Any] = {}
        for path, node in paths.items():
            if path.startswith("x-"):
                extensions[path] = node
                continue
            where = f"{document.name}: {path}"
            try:
                if not path.startswith("/"):
                    raise SpecError(f"{where}: a path must start with /")
                file, shared, operations = self.path_item(document.name, node, where,
                                                          document.name)
            except SpecError as error:
                self._unparsed(document, error)
                continue
            if not operations:
                extensions[path] = node
            for method, raw in operations:
                try:
                    operation = self.operation(document, path, method, file, shared, raw)
                    self._callbacks(document, operation, raw)
                except SpecError as error:
                    self._unparsed(document, error)
                    continue
                tag = tags.get(operation.module)
                title = document.module_title or operation.module
                source: Any = None
                if document.module and tags:
                    source = list(tags.values())
                    used.update(tags)
                elif tag:
                    source = tag
                    used.add(operation.module)
                described = (tag or (next(iter(tags.values()), {}) if document.module else {}))
                module = self.parsed.module(
                    document.group, operation.module, title,
                    str(described.get("description", "")), document.name, source)
                module.operations.append(operation)
        for name, node in webhooks.items():
            if name.startswith("x-"):
                extensions[name] = node
                continue
            try:
                self.parsed.callouts.append(
                    self.callout(document, name, "webhook", {"name": name, "webhook": node},
                                 [("", node)]))
            except SpecError as error:
                self._unparsed(document, error)
        self._spec(document, used, tags, extensions)

    def _spec(self, document: SourceDocument, used: set[str], tags: dict[str, Any],
              extensions: dict[str, Any]) -> None:
        content = document.content
        rest = {k: v for k, v in content.items() if k not in ("paths", "webhooks", "components")}
        components = {k: v for k, v in (content.get("components") or {}).items() if k != "schemas"}
        if components:
            rest["components"] = components
        if extensions:
            rest["paths_without_operations"] = extensions
        external = self._external.get(document.name)
        if external:
            rest["external"] = external
        if not (set(rest) - {"openapi", "tags"}) and set(tags) <= used:
            return
        info = content.get("info") if isinstance(content.get("info"), dict) else {}
        context = [f"OpenAPI version: {content.get('openapi')}"]
        if info.get("version") is not None:
            context.append(f"Specification version: {info['version']}")
        servers = [s.get("url") for s in content.get("servers") or [] if isinstance(s, dict)]
        if servers:
            context.append("Servers: " + ", ".join(str(s) for s in servers))
        schemes = (content.get("components") or {}).get("securitySchemes") or {}
        if schemes:
            context.append("Security schemes: " + ", ".join(
                f"{name} ({value.get('type', '?')})" for name, value in schemes.items()
                if isinstance(value, dict)))
        self.parsed.specs.append(Spec(
            document.group, str(info.get("title") or document.group),
            str(info.get("description") or ""), rest, "json", document.name, context))

    def _build_schemas(self) -> None:
        while self._pending:
            key, file, pointer, name, group = self._pending.popleft()
            try:
                self.parsed.add_schema(self._schema(key, file, pointer, name, group))
            except _WRONG_SHAPE as error:
                self.parsed.unparsed.append(f"{file}#{pointer}: {type(error).__name__}: {error}")

    def _schema(self, key: SchemaKey, file: str, pointer: str, name: str, group: str) -> Schema:
        value = at(self.files.values[file], pointer)
        if not pointer and file in self.documents and isinstance(value, dict):
            value = {k: v for k, v in value.items() if k not in ("$defs", "definitions")}
        if not isinstance(value, dict | bool):
            raise SpecError("a schema must be an object or a boolean")
        refs: list[SchemaKey] = []
        for ref, _ in walk_refs(value, schema=True):
            found, _, _ = self.resolve_schema(file, ref)
            if found and found != key:
                refs.append(found)
        node = value if isinstance(value, dict) else {}
        table = self.schemas.field_table(file, value)
        kind = node.get("type") or ("object" if "properties" in node else "")
        label = " or ".join(map(str, kind)) if isinstance(kind, list) else str(kind or "any")
        blocks = [] if table or "$ref" not in node else [
            Block("Alias", "text", str(node["$ref"]))]
        schemas = self.schemas
        return Schema(
            key=key, group=group, name=name, type_label=label,
            description=str(node.get("description") or ""),
            tables=[table] if table else [], blocks=blocks, source=value, source_language="json",
            refs=list(dict.fromkeys(refs)), file=file,
            examples=lambda: schemas.example_blocks(file, value))

    def read(self) -> None:
        ready = []
        for document in self.documents.values():
            try:
                self.register(document)
                ready.append(document)
            except SpecError as error:
                self._unparsed(document, error)
        for document in ready:
            try:
                if document.format == "openapi":
                    self.read_openapi(document)
                else:
                    self._read_jsonschema(document)
            except _WRONG_SHAPE as error:
                # A value of the wrong shape anywhere in the document: it is not read whole.
                self._unparsed(document, SpecError(f"{type(error).__name__}: {error}"))
        self._build_schemas()
        # Every `$ref` of every document must resolve, also in what no operation uses.
        for name, ref, _ in document_refs((d.name, d.format, d.content) for d in ready):
            try:
                self.files.resolve(name, ref)
            except SpecError as error:
                # An operation or a schema of this file may have reported it already.
                if not any(message.startswith((f"{name}: ", f"{name}#"))
                           and f"$ref {ref!r}" in message for message in self.parsed.unparsed):
                    self._unparsed(self.documents[name], error)

    def _read_jsonschema(self, document: SourceDocument) -> None:
        content = document.content
        declared = {k: content[k] for k in ("$schema", "$id", "$comment") if k in content}
        title = str(content.get("title") or document.group)
        self.parsed.specs.append(Spec(
            document.group, title, str(content.get("description") or ""), declared, "json",
            document.name,
            [f"JSON Schema dialect: {content.get('$schema', 'not declared')}"]))


def read(parsed: Parsed, documents: list[SourceDocument], others: dict[str, Any]) -> None:
    Reader(parsed, documents, others).read()


__all__ = ["METHODS", "UNTAGGED", "Reader", "dump", "read"]
