"""The model as OKF `dbobject` records, with a manifest row and a gap row for what they hold.

Records live under `db/`, the tier that hive-serve keeps out of the concept index. Each record
holds its source whole, in a fenced block behind a source mark, beside the readable tables.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from hive.apispec import parts
from hive.apispec.model import (
    Block,
    Callout,
    Module,
    Operation,
    Parsed,
    Schema,
    SchemaKey,
    Spec,
    SpecError,
    Table,
)
from hive.apispec.plugins import ExtraRecord, Plugin
from hive.apispec.readers.jsonschema import dump
from hive.apispec.redact import REASON, omit_secrets

RELATED_MAX = 25
USED_BY_MAX = 30
LISTED_MAX = 20  # source files and groups that front matter names
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_NAME_MAX = 120
# hive-serve does not read a card of these names, and a leading dot hides a file.
_RESERVED = frozenset({"index", "log"})
_BACKTICKS = re.compile(r"^\s*(`{3,})", re.MULTILINE)
# Characters that YAML reads as a line break or refuses, and that JSON writes as they are.
_YAML_UNSAFE = re.compile("[\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff]")


class Namer:
    """Stable file names; a name that had to change, or that collides, gets a hash."""

    def __init__(self) -> None:
        self._used: dict[tuple[str, str], str] = {}

    def name(self, scope: str, raw: str) -> str:
        digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()
        slug = _UNSAFE.sub("_", raw)[:_NAME_MAX]
        if slug != raw or not slug or slug.startswith(".") or slug.lower() in _RESERVED:
            slug = f"{slug.lstrip('.') or '_'}~{digest[:6]}"
        length = 6
        while self._used.get((scope, slug.lower()), raw) != raw:
            length += 4
            slug = f"{slug.split('~')[0]}~{digest[:length]}"
        self._used[(scope, slug.lower())] = raw
        return slug


def yaml_value(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return _YAML_UNSAFE.sub(lambda m: f"\\u{ord(m.group(0)):04x}", text)


def front(fields: dict[str, Any]) -> str:
    lines = ["---"] + [f"{key}: {yaml_value(value)}" for key, value in fields.items()] + ["---"]
    return "\n".join(lines) + "\n"


def inline(text: str) -> str:
    return " ".join(str(text).split("\n")).replace("\r", " ").strip()


def cell(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def code(text: str) -> str:
    """`text` as inline code. Nothing stays nothing: two bare backticks would be shown."""
    return f"`{text}`" if text else ""


def quote(text: str) -> list[str]:
    """Free text of a specification, quoted so that none of it can pass for record structure."""
    if not text.strip():
        return []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").strip("\n").split("\n")
    return [""] + [f"> {line}" if line else ">" for line in lines]


def fenced(language: str, text: str) -> list[str]:
    longest = max((len(m.group(1)) for m in _BACKTICKS.finditer(text)), default=0)
    ticks = "`" * max(3, longest + 1)
    return [f"{ticks}{language}", *text.split("\n"), ticks]


def source_block(language: str, source: Any) -> list[str]:
    text = source if language == "xml" else dump(source)
    return [parts.SOURCE_MARK, *fenced(language, text)]


def first_sentence(text: str, most: int = 200) -> str:
    text = " ".join(str(text).split())
    if len(text) <= most:
        return text
    cut = text[:most]
    end = max(cut.rfind(". "), cut.rfind("; "))
    return (cut[:end + 1] if end > 60 else cut.rsplit(" ", 1)[0]).strip()


def part_index(rid: str, regions: list[str], step: int) -> list[str]:
    """The list of the parts of a split record, with `step` parts to a row."""
    count = len(regions)
    notice = (f"This record is larger than {parts.LIMIT // 1000} KB. "
              f"Its {count} parts hold it whole, in order.")
    if step > 1:
        notice += f" A row names its first and last part. Part N has the id `{rid}~part-NNN`."
    lines = ["", "## Parts", "", notice, "", "| Part | Record | Holds |", "|---|---|---|"]
    for first in range(1, count + 1, step):
        last = min(first + step - 1, count)
        number = str(first)
        linked = f"[part {first} of {count}](/card/{rid}~part-{first:03d})"
        if last > first:
            number += f"-{last}"
            linked += f" to [part {last} of {count}](/card/{rid}~part-{last:03d})"
        lines.append(f"| {number} | {linked} | {cell(parts.holds(*regions[first - 1:last]))} |")
    return lines


def listed_files(files: list[str]) -> list[str]:
    """A section that names every source file, when front matter cannot."""
    if len(files) <= LISTED_MAX:
        return []
    return ["", "## Source files", "", *(f"- {inline(name)}" for name in files)]


def anchor_slug(text: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text.lower())).strip("-")[:100] or "op"


@dataclass
class Output:
    records: dict[str, str] = field(default_factory=dict)  # path below db/ -> text
    manifest: list[dict[str, Any]] = field(default_factory=list)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)


class Renderer:
    def __init__(self, parsed: Parsed, product: str, prefix: str, plugin: Plugin):
        self.parsed, self.product, self.plugin = parsed, product, plugin
        self.base = f"{prefix}/db"
        self.namer = Namer()
        self.out = Output()
        self.schema_ids: dict[SchemaKey, str] = {}
        self.variants: list[tuple[str, list[Schema]]] = []
        self.module_ids: dict[tuple[str, str], str] = {}
        self.modules_of: dict[str, list[tuple[str, str]]] = {}  # group -> (name, id)
        self.used_by: dict[str, dict[str, int]] = {}
        self.callouts_of: dict[str, list[tuple[str, str]]] = {}

    # -- identity ----------------------------------------------------------------------------

    def _closures(self) -> dict[SchemaKey, str]:
        """A hash of each schema together with everything it refers to."""
        schemas = self.parsed.schemas
        shallow = {}
        for key, schema in schemas.items():
            text = json.dumps([schema.source, schema.source_language,
                               [c for c in schema.context if isinstance(c, str)]], sort_keys=True)
            shallow[key] = hashlib.sha256(f"{schema.name}\0{text}".encode()).hexdigest()
        out = {}
        for key in schemas:
            seen: set[SchemaKey] = set()
            pending = [key]
            while pending:
                current = pending.pop()
                if current in seen or current not in schemas:
                    continue
                seen.add(current)
                pending.extend(schemas[current].refs)
            reached = "".join(sorted(shallow[k] for k in seen))
            out[key] = hashlib.sha256(f"{shallow[key]}{reached}".encode()).hexdigest()
        return out

    def identify_schemas(self) -> None:
        """One record for each variant of a schema name: equal schemas share a record, and a
        shared record never hides a difference in a nested schema."""
        closures = self._closures()
        names: dict[str, dict[str, list[Schema]]] = {}
        for key in sorted(self.parsed.schemas, key=lambda k: (k.scope, k.pointer)):
            schema = self.parsed.schemas[key]
            names.setdefault(schema.name, {}).setdefault(closures[key], []).append(schema)
        taken: set[str] = set()
        for name in sorted(names):
            single = len(names[name]) == 1
            for digest in sorted(names[name]):
                members = names[name][digest]
                groups = sorted({m.group for m in members})
                folder = groups[0] if len(groups) == 1 else "shared"
                folder = self.namer.name("folder", folder)
                raw = name if single and (len(groups) > 1 or len(members) == 1) \
                    else f"{name}~{digest[:8]}"
                rid = f"{self.base}/schemas/{folder}/{self.namer.name('schema/' + folder, raw)}"
                if rid in taken:
                    rid = f"{rid}~{digest[:12]}"
                taken.add(rid)
                self.variants.append((rid, members))
                for member in members:
                    self.schema_ids[member.key] = rid

    def identify_modules(self) -> None:
        for group, name in sorted(self.parsed.modules):
            folder = self.namer.name("folder", group)
            slug = self.namer.name(f"module/{folder}", name)
            rid = f"{self.base}/modules/{folder}/{slug}"
            self.module_ids[(group, name)] = rid
            self.modules_of.setdefault(group, []).append((name, rid))

    # -- text --------------------------------------------------------------------------------

    def link(self, key: SchemaKey) -> str:
        rid = self.schema_ids.get(key)
        if rid is None:
            raise SpecError(f"a reference to {key.scope}#{key.pointer} has no schema record")
        name = self.parsed.schemas[key].name.replace("[", "(").replace("]", ")")
        return f"[{name}](/card/{rid})"

    def text(self, value: str | tuple[str | SchemaKey, ...]) -> str:
        if isinstance(value, str):
            return value
        return "".join(self.link(v) if isinstance(v, SchemaKey) else v for v in value)

    def table(self, table: Table, heading: str) -> list[str]:
        lines = ["", f"{heading} {inline(table.title)}" if heading.startswith("#")
                 else f"**{inline(table.title)}**", ""]
        if not table.rows:
            return lines + ["none"]
        lines += ["| " + " | ".join(table.columns) + " |", "|" + "---|" * len(table.columns)]
        for row in table.rows:
            lines.append("| " + " | ".join(cell(self.text(c)) for c in row.cells) + " |")
        return lines

    def block(self, block: Block, heading: str) -> list[str]:
        title = f"{heading} {block.title}" if heading.startswith("#") else f"**{block.title}**"
        return ["", title, "", *fenced(block.language, block.text)]

    def related(self, keys: Sequence[SchemaKey]) -> list[str]:
        return list(dict.fromkeys(self.schema_ids[k] for k in keys
                                  if k in self.schema_ids))[:RELATED_MAX]

    def omit(self, text: str, file: str, location: str) -> str:
        """Text of a plug-in, without its secrets."""
        text, omitted = omit_secrets(text, file, location, self.parsed.copies)
        self.parsed.redactions += omitted
        return text

    # -- records -----------------------------------------------------------------------------

    def emit(self, rid: str, fields: dict[str, Any], body: str, row: dict[str, Any]) -> list[str]:
        """Store one record, split if it is too large. Returns the id that holds each anchor
        line, in the order the anchors occur."""
        path = rid[len(self.base) + 1:] + ".md"
        if path in self.out.records:
            raise SpecError(f"two records have the id {rid}")
        whole = front(fields) + "\n" + body + "\n"
        anchors = parts.anchors(body)
        if parts.size(whole) <= parts.LIMIT:
            self.out.records[path] = whole
            self.out.manifest.append(row)
            return [rid] * anchors
        regions = parts.split_body(body)
        count = len(regions)
        title = fields["title"]
        owners: list[str] = []
        part_rows = []
        for number, region in enumerate(regions, 1):
            pid = f"{rid}~part-{number:03d}"
            held = parts.holds(region)
            part_fields = {**fields, "title": f"{title} (part {number} of {count})",
                           "description": first_sentence(
                               f"Part {number} of {count} of {title}: {held}", 300),
                           "tags": [*fields["tags"], "part"], "related": [rid],
                           "part_of": rid, "part": number, "parts": count}
            heading = [f"# {inline(title)} (part {number} of {count})", "",
                       f"Part {number} of {count} of [the whole record](/card/{rid}).", ""]
            self.out.records[f"{path[:-3]}~part-{number:03d}.md"] = (
                front(part_fields) + "\n" + "\n".join(heading) + "\n" + region + "\n")
            owners += [pid] * parts.anchors(region)
            part_rows.append({**row, "id": pid, "title": part_fields["title"],
                              "description": part_fields["description"],
                              "tags": [*row["tags"], "part"], "part_of": rid})
        opening = front({**fields, "parts": count}) + "\n" + parts.head_of(body) + "\n"
        step = 1
        parent = opening + "\n".join(part_index(rid, regions, step)) + "\n"
        while parts.size(parent) > parts.LIMIT and step < count:
            step *= 2
            parent = opening + "\n".join(part_index(rid, regions, step)) + "\n"
        self.out.records[path] = parent
        self.out.manifest.append({**row, "parts": count})
        self.out.manifest.extend(part_rows)
        if len(owners) != anchors:
            raise SpecError(f"{rid}: splitting lost an operation anchor")
        return owners

    def fields(self, kind: str, title: str, description: str, group: str, tags: list[str],
               related: list[str], sources: list[str], **more: Any) -> dict[str, Any]:
        return {"type": "dbobject", "kind": kind, "title": inline(title),
                "description": description, "product": self.product, "module": group,
                "platform": [], "tags": [t for t in dict.fromkeys(tags) if t], "related": related,
                "sources": sources[:LISTED_MAX], **more}

    def row(self, rid: str, kind: str, fields: dict[str, Any], **more: Any) -> dict[str, Any]:
        return {"id": rid, "kind": kind, "module": fields["module"], "product": self.product,
                "title": fields["title"], "description": fields["description"],
                "tags": fields["tags"], **more}

    def operation(self, operation: Operation,
                  anchor: str) -> tuple[list[str], str, list[str], list[str]]:
        """(lines, request body label, gaps, related ids) of one operation section."""
        extra = self.plugin.operation(operation, self.parsed)
        label = (extra.request_body if extra else None) or operation.request_body
        gaps = operation.gaps + (extra.gaps if extra else [])
        lines = [f'<a id="{anchor}"></a>', f"### {operation.method} {inline(operation.path)}", "",
                 f"- Summary: {inline(operation.summary) or '(none)'}",
                 f"- operationId: {code(inline(operation.operation_id)) or '(none)'}",
                 f"- Tags: {inline(', '.join(operation.tags)) or '(none)'}",
                 f"- Source file: {inline(operation.file)}"]
        if operation.deprecated:
            lines.append("- Deprecated: yes")
        lines += [f"- {inline(note)}" for note in operation.notes]
        lines += quote(operation.description)
        for table in operation.tables:
            lines += self.table(table, "")
        for block in operation.blocks:
            lines += self.block(block, "")
        if extra and extra.lines:
            added = self.omit("\n".join(extra.lines), operation.file,
                              f"plug-in lines of {operation.method} {operation.path}")
            lines += ["", *added.split("\n")]
        lines += ["", "**Source**", "", *source_block(operation.source_language, operation.source),
                  ""]
        return lines, label, gaps, extra.related if extra else []

    def module(self, module: Module) -> None:
        rid = self.module_ids[(module.group, module.name)]
        sections: list[str] = []
        listing: list[str] = []
        endpoints: list[tuple[Operation, str, str, list[str]]] = []
        related: list[str] = []
        taken: dict[str, int] = {}
        for operation in module.operations:
            anchor = anchor_slug(f"{operation.method} {operation.path}")
            while anchor in taken:
                taken[anchor] += 1
                anchor = f"{anchor}-{taken[anchor]}"
            taken[anchor] = 1
            lines, label, gaps, extra = self.operation(operation, anchor)
            sections += lines
            listing.append(f"| {operation.method} | `{cell(operation.path)}` | "
                           f"{cell(operation.summary)} | {code(cell(operation.operation_id))} | "
                           f"{label} |")
            endpoints.append((operation, anchor, label, gaps))
            related += self.related(operation.refs) + extra
            for key in set(operation.refs):
                self.used_by.setdefault(self.schema_ids.get(key, ""), {}).setdefault(rid, 0)
                self.used_by[self.schema_ids.get(key, "")][rid] += 1
        count = len(module.operations)
        described = first_sentence(module.description)
        description = (f"{described.rstrip('.')}. " if described else "") + \
            f"{count} operation{'' if count == 1 else 's'}."
        fields = self.fields(
            "module", f"{module.group} / {module.title} (module)", description, module.group,
            ["module", module.group, module.name], list(dict.fromkeys(related))[:RELATED_MAX],
            module.files, operations=count)
        body = [f"# {inline(module.title)} ({inline(module.group)} module)", "",
                f"- Group: {inline(module.group)}",
                f"- Source files: {inline(', '.join(module.files))}",
                f"- Operations: {count}", *quote(module.description)]
        if listing:
            columns = "| Method | Path | Summary | operationId | Request body |"
            body += ["", "## Endpoints", "", columns, "|---|---|---|---|---|", *listing, "",
                     "## Operations", "", *sections]
        if module.source:
            language = "xml" if isinstance(module.source, str) else "json"
            body += ["", "## Module source", "", *source_block(language, module.source)]
        owners = self.emit(rid, fields, "\n".join(body),
                           self.row(rid, "module", fields, name=module.name, operations=count))
        for (operation, anchor, label, gaps), owner in zip(endpoints, owners, strict=True):
            tags = ["endpoint", module.group, operation.method, *operation.tags,
                    operation.operation_id, *gaps]
            self.out.manifest.append({
                "id": owner, "kind": "endpoint", "module": module.group, "product": self.product,
                "title": f"{operation.method} {inline(operation.path)}",
                "description": inline(operation.summary) or first_sentence(operation.description),
                "tags": [t for t in dict.fromkeys(tags) if t], "method": operation.method,
                "path": operation.path, "operation_id": operation.operation_id,
                "anchor": anchor, "request_body": label, "module_id": rid,
                "file": operation.file})
            self.out.gaps.append({
                "kind": "operation", "module": module.group, "module_id": rid,
                "method": operation.method, "path": operation.path,
                "operation_id": operation.operation_id, "request_body": label, "gaps": gaps})

    def schema(self, rid: str, members: list[Schema]) -> None:
        schema = members[0]
        groups = sorted({m.group for m in members})
        group = groups[0] if len(groups) == 1 else "shared"
        files = sorted({m.file for m in members})
        description = first_sentence(schema.description) or f"Schema {schema.name}"
        fields = self.fields(
            "schema", schema.name, description, group, ["schema", *groups[:6], schema.type_label],
            self.related(schema.refs), files, groups=groups[:LISTED_MAX])
        body = [f"# {inline(schema.name)}", *quote(schema.description), "",
                f"- Type: {inline(schema.type_label)}", f"- Groups: {inline(', '.join(groups))}",
                f"- Source files: {inline(', '.join(files[:LISTED_MAX]))}"
                + (f" and {len(files) - LISTED_MAX} more" if len(files) > LISTED_MAX else "")]
        body += [f"- {inline(self.text(line))}" for line in schema.context]
        for table in schema.tables:
            body += self.table(table, "##")
        examples = schema.examples() if self.plugin.example_bodies and schema.examples else []
        for block in schema.blocks + examples:
            body += self.block(block, "##")
        used = self.used_by.get(rid)
        if used:
            body += ["", "## Used by", ""]
            for module, count in sorted(used.items())[:USED_BY_MAX]:
                label = module.split("/modules/", 1)[1]
                body.append(f"- [{label}](/card/{module}) ({count} operations)")
            if len(used) > USED_BY_MAX:
                body.append(f"- and {len(used) - USED_BY_MAX} more modules")
        callouts = self.callouts_of.get(rid)
        if callouts:
            body += ["", "## Callouts on this schema", ""]
            body += [f"- [{inline(name)}](/card/{cid})" for cid, name in sorted(callouts)[:60]]
        body += listed_files(files)
        body += ["", "## Source", "", *source_block(schema.source_language, schema.source)]
        locations = sorted({(m.group, m.file if m.key.scope.startswith("file:") else "",
                             m.key.pointer) for m in members})
        self.emit(rid, fields, "\n".join(body), self.row(
            rid, "schema", fields, name=schema.name, groups=groups,
            locations=[list(item) for item in locations]))

    def callouts(self) -> None:
        grouped: dict[tuple[str, str, str], list[Callout]] = {}
        for callout in sorted(self.parsed.callouts,
                              key=lambda c: (c.callout_id, c.group, c.file)):
            text = json.dumps([callout.kind, callout.source,
                               [self.schema_ids.get(k, "") for k in callout.refs]],
                              sort_keys=True)
            digest = hashlib.sha256(text.encode()).hexdigest()
            grouped.setdefault((callout.callout_id, callout.kind, digest), []).append(callout)
        variants: dict[str, int] = {}
        for callout_id, _, _ in grouped:
            variants[callout_id] = variants.get(callout_id, 0) + 1
        for (callout_id, kind, digest), members in grouped.items():
            callout = members[0]
            groups = sorted({m.group for m in members})
            group = groups[0] if len(groups) == 1 else "shared"
            folder = self.namer.name("folder", group)
            raw = callout_id.replace(":", "__")
            if variants[callout_id] > 1:
                raw = f"{raw}~{digest[:8]}"
            rid = f"{self.base}/callouts/{folder}/{self.namer.name('callout/' + folder, raw)}"
            while rid[len(self.base) + 1:] + ".md" in self.out.records:
                rid = f"{rid}~{digest[:8]}"
            description = first_sentence(callout.description) or f"{kind} {callout_id}"
            files = sorted({m.file for m in members})
            fields = self.fields(
                "callout", f"{callout_id} ({kind} of {', '.join(groups[:3])})", description, group,
                ["callout", kind, *groups[:6]], self.related(callout.refs), files,
                groups=groups[:LISTED_MAX])
            body = [f"# {inline(callout_id)}", "", f"- Callout type: {inline(kind)}",
                    f"- Groups: {inline(', '.join(groups))}", *quote(callout.description)]
            for table in callout.tables:
                body += self.table(table, "##")
            for block in callout.blocks:
                body += self.block(block, "##")
            body += listed_files(files)
            body += ["", "## Source", "", *source_block("json", callout.source)]
            self.emit(rid, fields, "\n".join(body), self.row(
                rid, "callout", fields, callout_id=callout_id, groups=groups, copies=len(members)))
            for key in callout.refs:
                if key in self.schema_ids:
                    self.callouts_of.setdefault(self.schema_ids[key], []).append((rid, callout_id))

    def spec(self, spec: Spec) -> None:
        folder = "specs"
        rid = f"{self.base}/{folder}/{self.namer.name(folder, spec.group)}"
        number = 1
        while rid[len(self.base) + 1:] + ".md" in self.out.records:
            number += 1
            rid = f"{self.base}/{folder}/{self.namer.name(folder, f'{spec.group}-{number}')}"
        modules = self.modules_of.get(spec.group, [])
        description = first_sentence(spec.description) or f"Specification {spec.file}"
        fields = self.fields("spec", f"{spec.title} (specification)", description, spec.group,
                             ["spec", spec.group],
                             [module for _, module in modules][:RELATED_MAX], [spec.file])
        body = [f"# {inline(spec.title)} (specification)", "",
                f"- Source file: {inline(spec.file)}",
                *[f"- {inline(line)}" for line in spec.context], *quote(spec.description)]
        if modules:
            body += ["", "## Modules", ""]
            body += [f"- [{inline(name)}](/card/{module})" for name, module in modules]
        body += ["", "## Source", "", *source_block(spec.source_language, spec.source)]
        self.emit(rid, fields, "\n".join(body),
                  self.row(rid, "spec", fields, file=spec.file))

    def extra(self, record: ExtraRecord) -> None:
        segments = record.path.split("/")
        if len(segments) < 2 or any(s in ("", ".", "..") for s in segments) \
                or segments[0] in ("modules", "schemas", "callouts", "specs"):
            raise SpecError(f"plug-in record path {record.path!r} is not a place below db/ "
                            "that the engine leaves free")
        if record.kind in ("module", "endpoint", "schema", "callout", "spec"):
            raise SpecError(f"plug-in record kind {record.kind!r} belongs to the engine")
        if any(line.startswith("<!-- ") for line in record.body.split("\n")):
            raise SpecError(f"plug-in record {record.path}: a body line starts with <!-- ")
        record = replace(
            record, title=self.omit(record.title, record.path, "title"),
            description=self.omit(record.description, record.path, "description"),
            body=self.omit(record.body, record.path, "body"),
            tags=[self.omit(tag, record.path, "tags") for tag in record.tags])
        rid = f"{self.base}/{record.path}"
        fields = self.fields(record.kind, record.title, record.description, record.group,
                             record.tags, record.related, [])
        self.emit(rid, fields, record.body, self.row(rid, record.kind, fields, plugin=True))

    def render(self, skipped: dict[str, str]) -> Output:
        self.identify_schemas()
        self.identify_modules()
        for key in sorted(self.parsed.modules):
            self.module(self.parsed.modules[key])
        self.callouts()
        for rid, members in self.variants:
            self.schema(rid, members)
        for spec in sorted(self.parsed.specs, key=lambda s: (s.group, s.file)):
            self.spec(spec)
        for record in self.plugin.records(self.parsed, dict(self.module_ids)):
            self.extra(record)
        self.out.gaps += [{"kind": "file", "file": name, "gap": "not-a-specification",
                           "detail": reason} for name, reason in sorted(skipped.items())]
        self.out.gaps += [{"kind": "left-out", "file": r.file, "location": r.location,
                           "gap": "left-out", "reason": REASON, "state": "left out",
                           "actor": "code", "label": r.label, "detector": r.detector}
                          for r in self.parsed.redactions]
        order = {"spec": 0, "module": 1, "endpoint": 2, "schema": 3, "callout": 4}
        self.out.manifest.sort(key=lambda r: (r["module"], order.get(r["kind"], 5), r["id"],
                                              r["title"]))
        self.out.counts = {
            "operations": sum(len(m.operations) for m in self.parsed.modules.values()),
            "modules": len(self.parsed.modules), "schemas": len(self.parsed.schemas),
            "schema_records": len(self.variants), "callouts": len(self.parsed.callouts),
            "specs": len(self.parsed.specs)}
        return self.out


def render(parsed: Parsed, product: str, prefix: str, plugin: Plugin,
           skipped: dict[str, str]) -> Output:
    return Renderer(parsed, product, prefix, plugin).render(skipped)

