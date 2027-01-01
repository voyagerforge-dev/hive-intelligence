"""WSDL 1.1 and 2.0: one module for each port type or interface, one operation record each.

The schemas inside `types` are read as XSD. Messages, bindings and services stay whole in the
specification record.
"""
from __future__ import annotations

from dataclasses import dataclass

from hive.apispec.load import WSDL11_NS, WSDL20_NS, XSD_NS
from hive.apispec.model import (
    DOCUMENTED,
    NO_BODY,
    Operation,
    Parsed,
    Row,
    SchemaKey,
    SourceDocument,
    Spec,
    SpecError,
    Table,
    TypeText,
)
from hive.apispec.readers import xsd
from hive.apispec.readers.xmltree import Document, Node

_SOAP = ("http://schemas.xmlsoap.org/wsdl/soap/", "http://schemas.xmlsoap.org/wsdl/soap12/")


@dataclass
class Wsdl:
    source: SourceDocument
    document: Document
    version: str

    @property
    def namespace(self) -> str:
        return self.document.root.attributes.get("targetNamespace", "")

    @property
    def holder(self) -> str:
        """The name of the element that holds operations."""
        return "portType" if self.version == "1.1" else "interface"


@dataclass(eq=False)
class Message:
    file: str
    document: Document
    node: Node


def documentation(node: Node) -> str:
    return " ".join(d.all_text() for d in node.children
                    if d.local == "documentation" and d.namespace in (WSDL11_NS, WSDL20_NS))


class Reader:
    def __init__(self, parsed: Parsed, index: xsd.Index, documents: list[SourceDocument]):
        self.parsed, self.index = parsed, index
        self.files: list[Wsdl] = []
        self.messages: dict[tuple[str, str], list[Message]] = {}
        # (file of the port type, namespace, port type) -> SOAP details by operation name
        self.bound: dict[tuple[str, str, str], dict[str, str]] = {}
        for source in documents:
            try:
                document = Document(source.content)
                version = "1.1" if document.root.namespace == WSDL11_NS else "2.0"
                wsdl = Wsdl(source, document, version)
                self._schemas(wsdl)
                self.files.append(wsdl)
            except SpecError as error:
                self._unparsed(source, error)

    def _unparsed(self, source: SourceDocument, error: Exception) -> None:
        self.parsed.unparsed.append(f"{source.name}: {error}")

    def _schemas(self, wsdl: Wsdl) -> None:
        """Index the imports, the schemas of `types` and the messages, before any operation is
        read."""
        root = wsdl.document.root
        namespace = root.namespace
        for types in root.elements(namespace, "types"):
            for schema in types.elements(XSD_NS, "schema"):
                self.index.add_schema(wsdl.document, schema, wsdl.source.name, wsdl.source.group)
        for linked in root.elements(namespace, "import", "include"):
            location = linked.attributes.get("location")
            if location:
                self.index.link(wsdl.source.name, location, linked.attributes.get("namespace"))
        for message in root.elements(WSDL11_NS, "message"):
            name = message.attributes.get("name", "")
            declared = self.messages.setdefault((wsdl.namespace, name), [])
            if any(m.file == wsdl.source.name for m in declared):
                raise SpecError(f"message {name!r} is declared twice")
            declared.append(Message(wsdl.source.name, wsdl.document, message))

    def _bindings(self) -> None:
        holders: dict[tuple[str, str], set[str]] = {}
        for wsdl in self.files:
            root = wsdl.document.root
            for holder in root.elements(root.namespace, wsdl.holder):
                held = (wsdl.namespace, holder.attributes.get("name", ""))
                holders.setdefault(held, set()).add(wsdl.source.name)
        for wsdl in self.files:
            root = wsdl.document.root
            for binding in root.elements(root.namespace, "binding"):
                named = binding.attributes.get("type") or binding.attributes.get("interface")
                if not named:
                    continue
                try:
                    key = binding.qname(named)
                except SpecError as error:
                    self._unparsed(wsdl.source, error)
                    continue
                files = holders.get(key, set())
                for file in (files & {wsdl.source.name}
                             or files & self.index.reachable(wsdl.source.name) or files):
                    details = self.bound.setdefault((file, *key), {})
                    for operation in binding.elements(root.namespace, "operation"):
                        name = operation.attributes.get("name") or operation.attributes.get(
                            "ref", "").rpartition(":")[2]
                        for child in operation.children:
                            action = child.attributes.get("soapAction")
                            if child.namespace in _SOAP and action is not None:
                                details[name] = action
                        details.setdefault(name, "")

    def _message(self, node: Node, value: str,
                 file: str) -> list[tuple[str, str, TypeText, SchemaKey | None]]:
        """(message, part, element or type, its schema) for each part of one message."""
        key = node.qname(value)
        message = self.index.nearest(self.messages.get(key, []), file, f"message {value!r}")
        parts = []
        for part in message.node.elements(WSDL11_NS, "part"):
            attribute = "element" if "element" in part.attributes else "type"
            if attribute not in part.attributes:
                raise SpecError(f"a part of message {value!r} names no element and no type")
            target = self.index.find(attribute, part, part.attributes[attribute],
                                     message.file)
            text: TypeText = (target.key,) if target else (part.attributes[attribute],)
            parts.append((key[1], part.attributes.get("name", ""), text,
                          target.key if target else None))
        return parts

    def _operation(self, wsdl: Wsdl, holder: Node, node: Node, path: str) -> Operation:
        file = wsdl.source.name
        name = node.attributes.get("name") or node.attributes.get("ref", "").rpartition(":")[2]
        if not name:
            raise SpecError("an operation has no name")
        rows: list[Row] = []
        refs: list[SchemaKey] = []
        roles = ("input", "output", "fault", "infault", "outfault")
        has_input = False
        for child in node.elements(wsdl.document.root.namespace, *roles):
            role = child.local
            has_input = has_input or role == "input"
            if wsdl.version == "1.1":
                if "message" not in child.attributes:
                    raise SpecError(f"operation {name}: its {role} names no message")
                if role == "fault":
                    role = f"fault {child.attributes.get('name', '')}".strip()
                for message, part, text, key in self._message(child, child.attributes["message"],
                                                              file):
                    rows.append(Row((role, message, part, text)))
                    if key:
                        refs.append(key)
                continue
            value = child.attributes.get("element")
            if value is None:
                rows.append(Row((role, child.attributes.get("ref", ""), "", ("",))))
            elif value.startswith("#"):
                rows.append(Row((role, "", "", (value,))))
            else:
                target = self.index.find("element", child, value, file)
                rows.append(Row((role, "", "", (target.key,) if target else (value,))))
                if target:
                    refs.append(target.key)
        held = (file, wsdl.namespace, holder.attributes.get("name", ""))
        bound = self.bound.get(held, {})
        notes = []
        if bound.get(name):
            notes.append(f"SOAPAction: {bound[name]}")
        if node.attributes.get("pattern"):
            notes.append(f"Message exchange pattern: {node.attributes['pattern']}")
        description = documentation(node)
        return Operation(
            group=wsdl.source.group,
            module=wsdl.source.module or holder.attributes.get("name", ""),
            method="SOAP" if held in self.bound else "WSDL", path=path, operation_id=name,
            summary="", description=description,
            tags=[holder.attributes.get("name", "")], deprecated=False,
            request_body=DOCUMENTED if has_input else NO_BODY, notes=notes,
            tables=[Table("Messages", ("Role", "Message", "Part", "Element or type"), rows)],
            blocks=[], source=wsdl.document.source(node), source_language="xml",
            refs=list(dict.fromkeys(refs)), gaps=[] if description else ["no-description"],
            file=file)

    def _read(self, wsdl: Wsdl) -> None:
        document, root = wsdl.document, wsdl.document.root
        namespace = root.namespace
        holder_name = wsdl.holder
        known = {"documentation", "import", "include", "types", "binding", "service",
                 holder_name} | ({"message"} if wsdl.version == "1.1" else set())
        outside: list[str] = []
        for child in root.children:
            if child.namespace == namespace and child.local not in known:
                raise SpecError(f"unknown WSDL element {child.raw!r}")
            if child.namespace == namespace and child.local == holder_name:
                continue
            if child.namespace == namespace and child.local == "types":
                outside.append(document.shell(child, [
                    document.shell(inner, [document.source(c) for c in inner.children
                                           if c.local not in xsd.SPACES])
                    if inner.namespace == XSD_NS and inner.local == "schema"
                    else document.source(inner) for inner in child.children]))
                continue
            outside.append(document.source(child))
        for holder in root.elements(namespace, holder_name):
            name = holder.attributes.get("name")
            if not name:
                raise SpecError(f"a {holder_name} has no name")
            kept = document.shell(holder, [
                document.source(c) for c in holder.children
                if not (c.namespace == namespace and c.local == "operation")])
            module = self.parsed.module(
                wsdl.source.group, wsdl.source.module or name, name, documentation(holder),
                wsdl.source.name, kept)
            seen: dict[str, int] = {}
            for node in holder.elements(namespace, "operation"):
                operation_name = node.attributes.get("name") or node.attributes.get("ref", "")
                seen[operation_name] = seen.get(operation_name, 0) + 1
                path = f"{name}/{operation_name}"
                if seen[operation_name] > 1:
                    path = f"{path}#{seen[operation_name]}"
                try:
                    module.operations.append(self._operation(wsdl, holder, node, path))
                except SpecError as error:
                    self._unparsed(wsdl.source, SpecError(f"{path}: {error}"))
        self.parsed.specs.append(Spec(
            wsdl.source.group, root.attributes.get("name") or wsdl.source.group,
            documentation(root), document.shell(root, outside), "xml", wsdl.source.name,
            [f"WSDL version: {wsdl.version}",
             f"Target namespace: {wsdl.namespace or '(none)'}"]))

    def read(self) -> None:
        self._bindings()
        for wsdl in self.files:
            try:
                self._read(wsdl)
            except SpecError as error:
                self._unparsed(wsdl.source, error)
