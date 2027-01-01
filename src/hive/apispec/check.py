"""The round-trip check: read the records back and compare them with the specifications.

It does not use the readers or the renderer. It reads the specifications again on its own,
counts their operations, schemas and callouts, parses the records from disk, and compares the
two one to one: the whole source of each, and the names a reader of the tables relies on.
"""
from __future__ import annotations

import io
import json
import posixpath
import re
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast

from hive.apispec import parts
from hive.apispec.load import WSDL11_NS, XSD_NS, Input, xml_root
from hive.apispec.model import SourceDocument, SpecError
from hive.apispec.readers.refs import Files, at, document_refs, walk_refs
from hive.apispec.redact import holds_known_key, omit_credentials, omit_keys, remaining_keys

_VERBS = ("get", "put", "post", "delete", "options", "head", "patch", "trace", "query")
_ENGINE_KINDS = ("module", "schema", "callout", "spec")
_COMPONENTS = {"element": "element", "attribute": "attribute", "complexType": "type",
               "simpleType": "type", "group": "group", "attributeGroup": "attributeGroup",
               "notation": "notation"}
_LINK = re.compile(r"\[[^\]]*\]\(/card/([^)#\s]+)(?:#[^)]*)?\)")
_CELL = re.compile(r"(?<!\\)\|")
_FENCE = re.compile(r"^(`{3,})(.*)$")
UNTAGGED = "untagged"


# -- records ---------------------------------------------------------------------------------


@dataclass
class Section:
    anchor: str
    heading: str = ""
    source: tuple[str, str] | None = None
    tables: dict[str, list[list[str]]] = field(default_factory=dict)


@dataclass
class Body:
    """What a record body holds outside quoted text."""

    operations: list[Section] = field(default_factory=list)
    # sources outside an operation section, by the heading they stand under
    sources: list[tuple[str, str, str]] = field(default_factory=list)
    tables: dict[str, list[list[str]]] = field(default_factory=dict)
    links: list[str] = field(default_factory=list)


def cells(line: str) -> list[str]:
    return [c.strip().replace("\\|", "|") for c in _CELL.split(line.strip()[1:-1])]


def parse_body(text: str) -> Body:
    body = Body()
    lines = text.split("\n")
    section: Section | None = None
    heading = ""
    number = 0
    while number < len(lines):
        line = lines[number]
        opened = _FENCE.match(line)
        if opened:
            ticks, end = opened.group(1), number + 1
            while end < len(lines) and lines[end].rstrip() != ticks:
                end += 1
            if end == len(lines):
                raise ValueError("a code block does not end")
            if number and lines[number - 1] == parts.SOURCE_MARK:
                found = (opened.group(2), "\n".join(lines[number + 1:end]))
                if section:
                    section.source = found
                else:
                    body.sources.append((heading, *found))
            number = end + 1
            continue
        if line.startswith('<a id="'):
            section = Section(line.split('"')[1])
            body.operations.append(section)
            heading = ""
        elif line.startswith("## "):
            section, heading = None, line[3:]
        elif line.startswith("### ") and section:
            section.heading = line[4:]
        elif line.startswith("**") and line.endswith("**"):
            heading = line.strip("*") if section is None else heading
            if section:
                heading = line.strip("*")
        elif line.startswith("|") and number + 1 < len(lines) \
                and lines[number + 1].startswith("|---"):
            rows, number = [], number + 2
            while number < len(lines) and lines[number].startswith("|"):
                body.links += _LINK.findall(lines[number])
                rows.append(cells(lines[number]))
                number += 1
            (section.tables if section else body.tables)[heading] = rows
            continue
        if not line.startswith(">"):
            body.links += _LINK.findall(line)
        number += 1
    return body


def front_matter(text: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        raise ValueError("no front matter")
    head, mark, body = text[4:].partition("\n---\n")
    if not mark:
        raise ValueError("the front matter does not end")
    fields = {}
    for line in head.split("\n"):
        key, _, value = line.partition(": ")
        fields[key] = json.loads(value)
    return fields, body


@dataclass
class Records:
    base: str
    directory: Path
    rows: list[dict[str, Any]]
    problems: list[str] = field(default_factory=list)

    def path(self, rid: str) -> Path:
        return self.directory / f"{rid[len(self.base) + 1:]}.md"

    def exists(self, rid: str) -> bool:
        return rid.startswith(self.base + "/") and ".." not in rid and self.path(rid).is_file()

    def read(self, rid: str) -> tuple[dict[str, Any], str]:
        """Front matter and whole body of a record, put together again if it is split."""
        fields, body = front_matter(self.path(rid).read_text(encoding="utf-8"))
        count = fields.get("parts")
        if not count or fields.get("part_of"):
            return fields, body.strip("\n")
        texts = []
        for number in range(1, count + 1):
            pid = f"{rid}~part-{number:03d}"
            part_fields, text = front_matter(self.path(pid).read_text(encoding="utf-8"))
            if (part_fields.get("part_of"), part_fields.get("part"), part_fields.get("parts")) \
                    != (rid, number, count):
                raise ValueError(f"{pid} does not name its place in {rid}")
            texts.append(text)
        return fields, parts.join_parts(texts).strip("\n")


def structure(records: Records) -> None:
    """Files and manifest agree, no record is too large, and every link resolves."""
    problems = records.problems
    listed = Counter(r["id"] for r in records.rows if r["kind"] != "endpoint")
    problems += [f"{rid}: two manifest rows" for rid, n in listed.items() if n > 1]
    files = {f"{records.base}/{p.relative_to(records.directory).as_posix()[:-3]}"
             for p in records.directory.rglob("*.md")}
    problems += [f"{rid}: record with no manifest row" for rid in sorted(files - set(listed))]
    problems += [f"{rid}: manifest row with no record" for rid in sorted(set(listed) - files)]
    expected_parts = {f"{r['id']}~part-{n:03d}" for r in records.rows if r.get("parts")
                      for n in range(1, r["parts"] + 1)}
    actual_parts = {r["id"] for r in records.rows if r.get("part_of") and r["kind"] != "endpoint"}
    problems += [f"{rid}: parts and manifest disagree"
                 for rid in sorted(expected_parts ^ actual_parts)]
    folded = Counter(rid.lower() for rid in files)
    problems += [f"{rid}: two records differ only in case" for rid, n in folded.items() if n > 1]
    for rid in sorted(files):
        text = records.path(rid).read_text(encoding="utf-8")
        if parts.size(text) > parts.HARD_LIMIT:
            problems.append(f"{rid}: {parts.size(text)} bytes, over {parts.HARD_LIMIT}")
        try:
            _, own = front_matter(text)
            if "~part-" in rid:
                continue  # its text is read with the record that it is a part of
            # What the file shows, and for a split record the whole body behind it.
            links = parse_body(own).links + parse_body(records.read(rid)[1]).links
        except (ValueError, OSError) as error:
            problems.append(f"{rid}: cannot be read back: {error}")
            continue
        problems += [f"{rid}: link to {target} resolves to no record" for target in set(links)
                     if target.startswith(records.base + "/") and not records.exists(target)]


# -- expectations from the specifications ----------------------------------------------------


@dataclass
class Expected:
    # (group, METHOD, path, file) -> sources, with the module each belongs to
    operations: dict[tuple[str, str, str, str], list[tuple[str, Any]]] = field(
        default_factory=dict)
    # (group, file for a fragment else "", pointer) -> (file, schema name, source)
    schemas: dict[tuple[str, str, str], list[tuple[str, str, Any]]] = field(default_factory=dict)
    # (callout id, group) -> (file, source)
    callouts: dict[tuple[str, str], list[tuple[str, Any]]] = field(default_factory=dict)
    specs: dict[str, Any] = field(default_factory=dict)
    tags: list[tuple[str, Any]] = field(default_factory=list)
    folders: list[tuple[str, Any]] = field(default_factory=list)
    # id of an operation source -> the file its relative references start from
    bases: dict[int, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)

    def operation(self, document: SourceDocument, method: str, path: str, module: str,
                  source: Any) -> None:
        self.operations.setdefault((document.group, method, path, document.name), []).append(
            (module, source))

    def schema(self, key: tuple[str, str, str], file: str, name: str, source: Any) -> None:
        found = self.schemas.setdefault(key, [])
        if all(existing is not source and existing != source for *_, existing in found):
            found.append((file, name, source))

    def count(self) -> dict[str, int]:
        return {"operations": sum(map(len, self.operations.values())),
                "schemas": sum(map(len, self.schemas.values())),
                "callouts": sum(map(len, self.callouts.values()))}


def _follow(files: Files, file: str, node: Any) -> tuple[str, Any]:
    seen = set()
    while isinstance(node, dict) and isinstance(node.get("$ref"), str):
        file, pointer = files.resolve(file, node["$ref"])
        if (file, pointer) in seen:
            raise SpecError("circular $ref")
        seen.add((file, pointer))
        node = at(files.values[file], pointer)
    return file, node


def _path_item(files: Files, file: str, node: dict[str, Any]) -> tuple[str, dict, list]:
    if "$ref" in node:
        target, resolved = _follow(files, file, {"$ref": node["$ref"]})
        node = {**resolved, **{k: v for k, v in node.items() if k != "$ref"}}
        file = target
    operations = [(k, v) for k, v in node.items() if k in _VERBS]
    operations += list((node.get("additionalOperations") or {}).items())
    shared = {k: v for k, v in node.items()
              if k not in _VERBS and k != "additionalOperations"}
    return file, shared, operations


def _openapi(expected: Expected, files: Files, document: SourceDocument) -> None:
    content = document.content
    for name, schema in ((content.get("components") or {}).get("schemas") or {}).items():
        pointer = "/components/schemas/" + name.replace("~", "~0").replace("/", "~1")
        expected.schema((document.group, "", pointer), document.name, name, schema)
    used: set[str] = set()
    tags = {t["name"]: t for t in content.get("tags") or []
            if isinstance(t, dict) and isinstance(t.get("name"), str)}
    idle: dict[str, Any] = {}
    for path, node in (content.get("paths") or {}).items():
        if path.startswith("x-"):
            idle[path] = node
            continue
        base, shared, operations = _path_item(files, document.name, node)
        if not operations:
            idle[path] = node
        for method, operation in operations:
            module = document.module or (operation.get("tags") or [UNTAGGED])[0]
            used.update(tags if document.module else {module} & set(tags))
            source = {"method": method, "path": path, "path_item": shared, "operation": operation}
            expected.bases[id(source)] = base
            expected.operation(document, method.upper(), path, module, source)
            owner = str(operation.get("operationId", "")) or f"{method.upper()} {path}"
            for name, callback in (operation.get("callbacks") or {}).items():
                expected.callouts.setdefault((f"{owner}.{name}", document.group), []).append(
                    (document.name, {"operation": owner, "name": name, "callback": callback}))
    for name, node in (content.get("webhooks") or {}).items():
        if name.startswith("x-"):
            idle[name] = node
            continue
        expected.callouts.setdefault((name, document.group), []).append(
            (document.name, {"name": name, "webhook": node}))
    rest = {k: v for k, v in content.items() if k not in ("paths", "webhooks", "components")}
    components = {k: v for k, v in (content.get("components") or {}).items() if k != "schemas"}
    if components:
        rest["components"] = components
    if idle:
        rest["paths_without_operations"] = idle
    expected.tags += [(document.name, tag) for tag in tags.values()]
    if set(rest) - {"openapi", "tags"} or not set(tags) <= used:
        expected.specs[document.name] = rest


def _jsonschema(expected: Expected, document: SourceDocument) -> None:
    content = document.content
    title = content.get("title")
    root = {k: v for k, v in content.items() if k not in ("$defs", "definitions")}
    expected.schema((document.group, "", ""), document.name,
                    title if isinstance(title, str) and title else document.group, root)
    for holder in ("$defs", "definitions"):
        for name, schema in (content.get(holder) or {}).items():
            pointer = f"/{holder}/" + name.replace("~", "~0").replace("/", "~1")
            expected.schema((document.group, "", pointer), document.name, name, schema)
    expected.specs[document.name] = {
        k: content[k] for k in ("$schema", "$id", "$comment") if k in content}


def _fragments(expected: Expected, files: Files, documents: list[SourceDocument]) -> None:
    """Schemas in files that are not specifications themselves, reached through `$ref`."""
    own = {d.name for d in documents}
    seen: set[tuple[str, str, bool]] = set()
    pending = list(document_refs((d.name, d.format, d.content) for d in documents))
    while pending:
        file, ref, in_schema = pending.pop()
        try:
            target, pointer = files.resolve(file, ref)
        except SpecError as error:
            expected.problems.append(f"{file}: {error}")
            continue
        if target in own or (target, pointer, in_schema) in seen:
            continue
        seen.add((target, pointer, in_schema))
        if in_schema:
            segments = pointer.split("/")
            for holder in (["", "components", "schemas"], ["", "definitions"], ["", "$defs"]):
                if segments[:len(holder)] == holder and len(segments) > len(holder):
                    pointer = "/".join(segments[:len(holder) + 1])
            expected.schema(("", target, pointer), target, "", at(files.values[target], pointer))
        pending += [(target, inner, in_schema or inside) for inner, inside in
                    walk_refs(at(files.values[target], pointer), schema=in_schema)]


@dataclass
class Element:
    node: ET.Element
    namespaces: dict[str, str]


def _xml(data: bytes) -> tuple[ET.Element, dict[ET.Element, dict[str, str]]]:
    """The tree of a file and the namespace prefixes in scope at each element."""
    xml_root(data)  # refuses a DOCTYPE, so no entity is ever expanded
    scopes: dict[ET.Element, dict[str, str]] = {}
    stack: list[dict[str, str]] = [{}]
    declared: dict[str, str] = {}
    root = None
    for event, value in ET.iterparse(io.BytesIO(data), events=("start-ns", "start", "end")):
        if event == "start-ns":
            prefix, uri = cast("tuple[str, str]", value)  # the value of this event
            declared[prefix] = uri
        elif event == "start":
            stack.append({**stack[-1], **declared})
            declared = {}
            scopes[value] = stack[-1]
            root = value if root is None else root
        else:
            stack.pop()
    assert root is not None
    return root, scopes


def _same(left: ET.Element, right: ET.Element) -> bool:
    return (left.tag == right.tag and left.attrib == right.attrib
            and (left.text or "").strip() == (right.text or "").strip()
            and len(left) == len(right)
            and all(_same(a, b) and (a.tail or "").strip() == (b.tail or "").strip()
                    for a, b in zip(left, right, strict=True)))


def _written(element: Element, source: str) -> bool:
    """True when `source` reads as exactly this element."""
    declared = " ".join(
        f'xmlns{":" + prefix if prefix else ""}="{uri.replace("&", "&amp;")}"'
        for prefix, uri in element.namespaces.items() if prefix != "xml")
    try:
        wrapper = ET.fromstring(f"<wrapper {declared}>{source}</wrapper>")
    except ET.ParseError:
        return False
    return len(wrapper) == 1 and _same(wrapper[0], element.node)


def _tag(node: ET.Element) -> tuple[str, str]:
    namespace, _, local = node.tag.rpartition("}")
    return namespace.removeprefix("{"), local


def _schema_components(expected: Expected, document: SourceDocument, schema: ET.Element,
                       scopes: dict) -> None:
    namespace = schema.get("targetNamespace", "")
    for child in schema:
        space, local = _tag(child)
        if space == XSD_NS and local in _COMPONENTS:
            name = child.get("name", "")
            pointer = f"{_COMPONENTS[local]}:{{{namespace}}}{name}"
            expected.schema((document.group, "", pointer), document.name, name,
                            Element(child, scopes[child]))


def _outside_schema(schema: ET.Element) -> ET.Element:
    copy = ET.Element(schema.tag, schema.attrib)
    copy.extend([c for c in schema
                 if not (_tag(c)[0] == XSD_NS and _tag(c)[1] in _COMPONENTS)])
    return copy


def _xsd(expected: Expected, document: SourceDocument) -> None:
    root, scopes = _xml(document.content)
    _schema_components(expected, document, root, scopes)
    expected.specs[document.name] = Element(_outside_schema(root), scopes[root])


def _wsdl(expected: Expected, document: SourceDocument,
          bound: set[tuple[str, str, str]]) -> None:
    root, scopes = _xml(document.content)
    namespace = _tag(root)[0]
    holder = "portType" if namespace == WSDL11_NS else "interface"
    outside = ET.Element(root.tag, root.attrib)
    for child in root:
        space, local = _tag(child)
        if (space, local) == (namespace, holder):
            name = child.get("name", "")
            seen: Counter[str] = Counter()
            kept = ET.Element(child.tag, child.attrib)
            for operation in child:
                if _tag(operation) != (namespace, "operation"):
                    kept.append(operation)
                    continue
                called = operation.get("name") or operation.get("ref") or ""
                seen[called] += 1
                path = f"{name}/{operation.get('name') or called.rpartition(':')[2]}"
                if seen[called] > 1:
                    path = f"{path}#{seen[called]}"
                module = document.module or name
                held = (document.name, root.get("targetNamespace", ""), name)
                expected.operation(document, "SOAP" if held in bound else "WSDL", path, module,
                                   Element(operation, scopes[operation]))
            expected.folders.append((document.name, Element(kept, scopes[child])))
        elif (space, local) == (namespace, "types"):
            types = ET.Element(child.tag, child.attrib)
            for inner in child:
                if _tag(inner) == (XSD_NS, "schema"):
                    _schema_components(expected, document, inner, scopes)
                    types.append(_outside_schema(inner))
                else:
                    types.append(inner)
            outside.append(types)
        else:
            outside.append(child)
    expected.specs[document.name] = Element(outside, scopes[root])


def _bound(documents: list[SourceDocument]) -> set[tuple[str, str, str]]:
    """(file, namespace, name) of every port type or interface that a binding means: the one of
    its own file, else those of the files it imports, else every one of that name."""
    declared: dict[tuple[str, str], set[str]] = {}
    imports: dict[str, set[str]] = {}
    bindings: list[tuple[str, tuple[str, str]]] = []
    for document in documents:
        root, scopes = _xml(document.content)
        namespace = _tag(root)[0]
        holder = "portType" if namespace == WSDL11_NS else "interface"
        for child in root:
            space, local = _tag(child)
            if space != namespace:
                continue
            if local == holder:
                key = (root.get("targetNamespace", ""), child.get("name", ""))
                declared.setdefault(key, set()).add(document.name)
            elif local in ("import", "include") and child.get("location"):
                imports.setdefault(document.name, set()).add(posixpath.normpath(posixpath.join(
                    posixpath.dirname(document.name), child.get("location", ""))))
            elif local == "binding":
                named = child.get("type") or child.get("interface")
                if named:
                    prefix, _, local = named.rpartition(":")
                    bindings.append((document.name, (scopes[child].get(prefix, ""), local)))
    out: set[tuple[str, str, str]] = set()
    for file, key in bindings:
        reached, pending = {file}, [file]
        while pending:
            found = imports.get(pending.pop(), set()) - reached
            reached |= found
            pending += found
        files = declared.get(key, set())
        out |= {(f, *key) for f in files & {file} or files & reached or files}
    return out


def _postman(expected: Expected, documents: list[SourceDocument]) -> None:
    for document in documents:
        content = document.content

        def walk(folders: list[str], items: list, names: Counter, document=document) -> None:
            requests = [i for i in items if "request" in i]
            module = " / ".join(folders) or "requests"
            if requests or folders:
                names[module] += 1
                if names[module] > 1:
                    module = f"{module} ({names[module]})"
            for item in requests:
                request = item["request"]
                url = request if isinstance(request, str) else request.get("url")
                method = "GET" if isinstance(request, str) else \
                    str(request.get("method") or "GET").upper()
                path = _url(url).split("?", 1)[0] or "/"
                expected.operation(document, method, path, document.module or module,
                                   {"folder": folders, "item": item})
            for item in items:
                if "request" not in item:
                    expected.folders.append(
                        (document.name, {k: v for k, v in item.items() if k != "item"}))
                    walk([*folders, str(item.get("name") or "folder")], item["item"], names)

        walk([], content["item"], Counter())
        expected.specs[document.name] = {k: v for k, v in content.items() if k != "item"}


def _url(url: Any) -> str:
    if isinstance(url, str):
        return url
    if isinstance(url.get("raw"), str):
        return url["raw"]
    host, path = url.get("host", []), url.get("path", [])
    host = ".".join(host) if isinstance(host, list) else str(host)
    if isinstance(path, list):
        path = "/".join(str(p.get("value", "")) if isinstance(p, dict) else str(p) for p in path)
    scheme = f"{url['protocol']}://" if url.get("protocol") else ""
    return f"{scheme}{host}/{path}" if path else f"{scheme}{host}"


def expectations(found: Input) -> Expected:
    expected = Expected()
    by: dict[str, list[SourceDocument]] = {}
    for document in found.documents:
        by.setdefault(document.format, []).append(document)
    described = by.get("openapi", []) + by.get("json-schema", [])
    files = Files({**found.others, **{d.name: d.content for d in described}})
    expected.problems += files.unreadable
    try:
        bound = _bound(by.get("wsdl", []))
    except (SpecError, ET.ParseError) as error:
        expected.problems.append(f"WSDL bindings: {error}")
        bound = set()
    steps: list[tuple[SourceDocument, Any]] = \
        [(d, lambda d=d: _openapi(expected, files, d)) for d in by.get("openapi", [])] + \
        [(d, lambda d=d: _jsonschema(expected, d)) for d in by.get("json-schema", [])] + \
        [(d, lambda d=d: _xsd(expected, d)) for d in by.get("xsd", [])] + \
        [(d, lambda d=d: _wsdl(expected, d, bound)) for d in by.get("wsdl", [])]
    for document, step in steps:
        try:
            step()
        except (SpecError, ET.ParseError, AttributeError, TypeError, KeyError) as error:
            expected.problems.append(f"{document.name}: {type(error).__name__}: {error}")
    _fragments(expected, files, described)
    try:
        _postman(expected, by.get("postman", []))
    except (AttributeError, TypeError, KeyError) as error:
        expected.problems.append(f"Postman collections: {type(error).__name__}: {error}")
    for document in by.get("postman-environment", []):
        expected.specs[document.name] = document.content
    for document in by.get("callouts", []):
        for entry in document.content["callouts"]:
            expected.callouts.setdefault((str(entry["id"]), document.group), []).append(
                (document.name, entry))
    return expected


# -- comparison ------------------------------------------------------------------------------


def _matches(expected: Any, source: tuple[str, str] | None) -> bool:
    if source is None:
        return False
    language, text = source
    if isinstance(expected, Element):
        return language == "xml" and _written(expected, text)
    if language != "json":
        return False
    try:
        return json.loads(text) == expected
    except ValueError:
        return False


def _cell_text(value: str) -> str:
    return value.replace("\r", " ").replace("\n", " ").strip()


def _parameter_names(files: Files, file: str, source: dict[str, Any]) -> Counter:
    merged: dict[tuple[str, str], str] = {}
    for holder in (source["path_item"], source["operation"]):
        for raw in holder.get("parameters") or []:
            _, value = _follow(files, file, raw)
            merged[(value["name"], value["in"])] = "yes" if value.get("required") else "no"
    return Counter((_cell_text(n), _cell_text(i), r) for (n, i), r in merged.items())


def _projection(files: Files, base: str, document: SourceDocument, source: Any,
                section: Section, row: dict[str, Any]) -> list[str]:
    """What the readable part of one operation record must say about its source."""
    problems = []
    if section.heading != f"{row['method']} {' '.join(row['path'].split(chr(10)))}".strip():
        problems.append("the heading is not the method and path")
    if document.format != "openapi":
        return problems
    operation = source["operation"]
    shown = Counter((r[0], r[1], r[2]) for r in section.tables.get("Parameters", []))
    if shown != _parameter_names(files, base, source):
        problems.append("the parameter table differs from the parameters")
    codes = {code for code in operation.get("responses") or {} if not code.startswith("x-")}
    if {r[0] for r in section.tables.get("Responses", [])} != codes:
        problems.append("the response table differs from the response codes")
    if str(operation.get("operationId", "")) != row.get("operation_id"):
        problems.append("the operationId differs")
    if (operation.get("requestBody") is None) != (row.get("request_body") == "none"):
        problems.append("the request body label differs")
    return problems


def operations(records: Records, expected: Expected, found: Input) -> None:
    problems = records.problems
    documents = {d.name: d for d in found.documents}
    files = Files({**found.others, **{d.name: d.content for d in found.documents
                                      if d.format in ("openapi", "json-schema")}})
    # The rows of the parts of a split module repeat its row: the module is read once, whole.
    modules = {r["id"]: r for r in records.rows
               if r["kind"] == "module" and "name" in r and "part_of" not in r}
    by_module: dict[str, list[dict[str, Any]]] = {}
    for row in records.rows:
        if row["kind"] == "endpoint":
            by_module.setdefault(row["module_id"], []).append(row)
    remaining = {key: list(value) for key, value in expected.operations.items()}
    sections = 0
    for rid in sorted(set(modules) | set(by_module)):
        if rid not in modules or not records.exists(rid):
            problems.append(f"{rid}: operations point to a module that has no record")
            continue
        _, text = records.read(rid)
        body = parse_body(text)
        sections += len(body.operations)
        anchored = {s.anchor: s for s in body.operations}
        rows = by_module.get(rid, [])
        if len(rows) != len(body.operations) or len(anchored) != len(body.operations):
            problems.append(f"{rid}: {len(body.operations)} operation sections, "
                            f"{len(rows)} manifest rows")
        for row in rows:
            where = f"{row['file']}: {row['id']} {row['method']} {row['path']}"
            section = anchored.get(row["anchor"])
            if section is None:
                problems.append(f"{where}: no section with its anchor")
                continue
            holder = records.path(row["id"]).read_text(encoding="utf-8")
            if f'<a id="{row["anchor"]}"></a>' not in holder:
                problems.append(f"{where}: the record it names does not hold its anchor")
            key = (row["module"], row["method"], row["path"], row["file"])
            candidates = remaining.get(key, [])
            for number, (module, source) in enumerate(candidates):
                if _matches(source, section.source):
                    del candidates[number]
                    if modules[rid]["name"] != module \
                            and not modules[rid]["name"].startswith(f"{module} ("):
                        problems.append(f"{where}: it belongs to module {module!r}")
                    document = documents[row["file"]]
                    base = expected.bases.get(id(source), document.name)
                    problems += [f"{where}: {p}" for p in
                                 _projection(files, base, document, source, section, row)]
                    break
            else:
                problems.append(f"{where}: no such operation with this source in the "
                                "specification")
    for (group, method, path, file), left in sorted(remaining.items()):
        problems += [f"{file}: {method} {path}: operation without a record"] * len(left)
    parsed = expected.count()["operations"]
    rows_total = sum(map(len, by_module.values()))
    if not parsed == rows_total == sections:
        problems.append(f"operation counts differ: {parsed} in the specifications, "
                        f"{rows_total} manifest rows, {sections} record sections")


def _field_names(source: Any) -> tuple[list[tuple[str, str]], bool]:
    """(top-level field, required) of a JSON schema."""
    if not isinstance(source, dict) or "$ref" in source:
        return [], True
    required = source.get("required")
    required = set(required) if isinstance(required, list) else set()
    properties = source.get("properties")
    if not isinstance(properties, dict):
        return [], True
    return [(_cell_text(n), "yes" if n in required else "no") for n in properties], False


def _xml_fields(node: ET.Element) -> Counter:
    """The path of every element and attribute below `node`. A dot joins the names of a path,
    and a name may hold dots itself, so a path is compared whole."""
    paths: Counter = Counter()
    pending = [(child, "") for child in node]
    while pending:
        child, prefix = pending.pop()
        space, local = _tag(child)
        if (space, local) == (XSD_NS, "annotation"):
            continue
        if space == XSD_NS and local in ("element", "attribute"):
            name = child.get("name") or child.get("ref", "").rpartition(":")[2]
            path = prefix + ("@" if local == "attribute" else "") + name
            paths[_cell_text(path)] += 1
            prefix = f"{path}."
        pending.extend((inner, prefix) for inner in child)
    return paths


def schemas(records: Records, expected: Expected) -> None:
    problems = records.problems
    located: dict[tuple[str, str, str], list[str]] = {}
    for row in records.rows:
        if row["kind"] == "schema" and not row.get("part_of"):
            for location in row["locations"]:
                located.setdefault(tuple(location), []).append(row["id"])  # type: ignore[arg-type]
    anywhere: dict[tuple[str, ...], list[str]] = {}  # (file, pointer) -> records, any group
    held_at: dict[str, list[tuple[str, str, str]]] = {}
    for key, ids in located.items():
        anywhere.setdefault(key[1:], []).extend(ids)
        for rid in ids:
            held_at.setdefault(rid, []).append(key)
    cache: dict[str, Body] = {}
    claimed: set[tuple[tuple[str, str, str], str]] = set()
    for key, variants in sorted(expected.schemas.items()):
        _, file, pointer = key
        candidates = anywhere.get(key[1:], []) if file else located.get(key, [])
        for origin, name, source in variants:
            for rid in candidates:
                if rid not in cache:
                    if not records.exists(rid):
                        continue
                    cache[rid] = parse_body(records.read(rid)[1])
                body = cache[rid]
                held = [s[1:] for s in body.sources if s[0] == "Source"]
                if held and _matches(source, held[0]):
                    if file:
                        claimed.update((k, rid) for k in held_at[rid] if k[1:] == key[1:])
                    else:
                        claimed.add((key, rid))
                    problems += [f"{origin}: {rid}: {p}"
                                 for p in _schema_projection(source, body)]
                    break
            else:
                problems.append(f"{origin}#{pointer} {name}: schema without a record "
                                "that holds its source")
    for key, ids in sorted(located.items()):
        # A record is at fault with a file only when one file alone declares its location.
        origins = {key[1]} - {""} or {origin for origin, *_ in expected.schemas.get(key, [])}
        prefix = f"{origins.pop()}: " if len(origins) == 1 else ""
        problems += [f"{prefix}{rid}: no schema {key[2]!r} of {key[0]!r} with this source"
                     for rid in ids if (key, rid) not in claimed]


def _schema_projection(source: Any, body: Body) -> list[str]:
    rows = body.tables.get("Fields", [])
    if isinstance(source, Element):
        if _tag(source.node)[1] == "simpleType":
            return []
        # A row such as `(any)` stands for no element or attribute, and no XML name holds "(".
        counted = Counter(r[0] for r in rows if not r[0].rsplit(".", 1)[-1].startswith("("))
        message = "the field table differs from the elements and attributes"
        return [] if counted == _xml_fields(source.node) else [message]
    names, nothing = _field_names(source)
    if nothing:
        return []
    shown = {(r[0], r[2]) for r in rows}
    missing = [n for n, required in names if (n, required) not in shown]
    return [f"the field table lacks {missing[:5]}"] if missing else []


def others(records: Records, expected: Expected) -> None:
    """Callouts, specification records, tags and folders."""
    problems = records.problems
    callouts = [r for r in records.rows if r["kind"] == "callout" and not r.get("part_of")]
    sources: dict[str, Any] = {}
    for row in callouts:
        if records.exists(row["id"]):
            held = [s for s in parse_body(records.read(row["id"])[1]).sources if s[0] == "Source"]
            sources[row["id"]] = held[0][1:] if held else None
    by_key: dict[tuple[str, str], list[str]] = {}
    for row in callouts:
        for group in row["groups"]:
            by_key.setdefault((row["callout_id"], group), []).append(row["id"])
    used: set[tuple[str, str, str]] = set()
    for (callout_id, group), wanted in sorted(expected.callouts.items()):
        for file, source in wanted:
            for rid in by_key.get((callout_id, group), []):
                if _matches(source, sources.get(rid)):
                    used.add((callout_id, group, rid))
                    break
            else:
                problems.append(f"{file}: callout {callout_id} of {group}: no record holds "
                                "its source")
    for (callout_id, group), ids in sorted(by_key.items()):
        problems += [f"{rid}: no callout {callout_id} of {group} with this source"
                     for rid in ids if (callout_id, group, rid) not in used]
    copies = sum(r["copies"] for r in callouts)
    if copies != expected.count()["callouts"]:
        problems.append(f"callout counts differ: {expected.count()['callouts']} in the "
                        f"specifications, {copies} in the records")

    held_specs: dict[str, tuple[str, str]] = {}
    module_sources: list[tuple[str, str]] = []
    for row in records.rows:
        if row.get("part_of") or not records.exists(row["id"]):
            continue
        if row["kind"] == "spec":
            found = [s for s in parse_body(records.read(row["id"])[1]).sources if s[0] == "Source"]
            if found:
                held_specs[row["file"]] = found[0][1:]
        elif row["kind"] == "module":
            body = parse_body(records.read(row["id"])[1])
            module_sources += [s[1:] for s in body.sources if s[0] == "Module source"]
    for file, wanted in sorted(expected.specs.items()):
        source = held_specs.get(file)
        if source and source[0] == "json" and isinstance(wanted, dict):
            value = json.loads(source[1])
            value.pop("external", None)
            if value != wanted:
                problems.append(f"{file}: the specification record differs from the document")
        elif not _matches(wanted, source):
            problems.append(f"{file}: no specification record holds the rest of the document")
    in_specs: list[Any] = []
    for language, text in held_specs.values():
        if language == "json":
            in_specs += json.loads(text).get("tags") or []
    parsed = [json.loads(text) for language, text in module_sources if language == "json"]
    for file, tag in expected.tags:
        if tag not in in_specs and not any(tag == m or (isinstance(m, list) and tag in m)
                                           for m in parsed):
            problems.append(f"{file}: tag {tag.get('name')!r} is in no record")
    xml_sources = [m for m in module_sources if m[0] == "xml"]
    for file, folder in expected.folders:
        if isinstance(folder, Element):
            if not any(_matches(folder, source) for source in xml_sources):
                problems.append(f"{file}: a port type is in no module record")
        elif folder not in parsed:
            problems.append(f"{file}: folder {folder.get('name')!r} is in no module record")


def _unspaced(text: str) -> str:
    return "".join(text.split())


def secrets(records: Records, found: Input, extra: list[Path]) -> None:
    """No key or token of a known format stands anywhere in the output. Those that can be left
    out in place are gone, so one that is found stands where a person must look. The problem names
    the input file that holds it, and else the record."""
    held: dict[Path, str] = {}
    for path in [*records.directory.rglob("*.md"), *extra]:
        text = path.read_text(encoding="utf-8")
        if holds_known_key(text):
            held[path] = _unspaced(text)
    if not held:
        return
    problems: dict[str, None] = {}
    explained: set[Path] = set()
    for file, location, key in remaining_keys(found.documents, found.others):
        shown = {path for path, text in held.items() if _unspaced(key) in text}
        if shown:
            problems[f"{file}: a key or token of a known format stands where nothing removes it, "
                     f"at {location}"] = None
            explained |= shown
    for path in held.keys() - explained:
        name = omit_keys(path.relative_to(records.directory).as_posix(), "", "")[0]
        problems[f"{name}: holds a key or token of a known format"] = None
    records.problems += sorted(problems)


def read_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            yield json.loads(line)


@dataclass
class Report:
    counts: dict[str, int]
    problems: list[str]


def check(found: Input, directory: Path, base: str) -> Report:
    """Compare the records in `directory` (the `db` folder, whose id is `base`) with `found`."""
    manifest, gaps = directory / "manifest.jsonl", directory / "gaps.jsonl"
    if not manifest.is_file() or not gaps.is_file():
        return Report({}, [f"{directory} holds no manifest.jsonl and gaps.jsonl"])
    records = Records(base, directory, list(read_jsonl(manifest)))
    given = found
    cleaned = omit_credentials(given.documents, given.others)
    found = replace(given, documents=cleaned.documents, others=cleaned.others)
    records.problems += found.unparsed
    structure(records)
    expected = expectations(found)
    records.problems += expected.problems
    if not records.problems:
        operations(records, expected, found)
        schemas(records, expected)
        others(records, expected)
        secrets(records, given, [manifest, gaps])
    rows = sum(1 for r in read_jsonl(gaps) if r["kind"] == "operation")
    counts = expected.count()
    if rows != counts["operations"]:
        records.problems.append(f"gap counts differ: {counts['operations']} operations, "
                                f"{rows} gap rows")
    return Report(counts, records.problems)
