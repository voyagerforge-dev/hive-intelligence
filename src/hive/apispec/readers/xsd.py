"""XSD: one schema record for each global component, with its elements, types and cardinality."""
from __future__ import annotations

import posixpath
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import unquote

from hive.apispec.load import XSD_NS
from hive.apispec.model import Parsed, Row, Schema, SchemaKey, Spec, SpecError, Table, TypeText
from hive.apispec.readers.xmltree import XML_NS, Document, Node

COLUMNS = ("Field", "Type", "Required", "Cardinality", "Constraints", "Description")
# top-level component -> its symbol space
SPACES = {
    "element": "element", "attribute": "attribute", "complexType": "type", "simpleType": "type",
    "group": "group", "attributeGroup": "attributeGroup", "notation": "notation",
}
_OUTSIDE = frozenset({"annotation", "include", "import", "redefine", "override",
                      "defaultOpenContent"})
_BUILTIN = frozenset({XSD_NS, XML_NS, "http://schemas.xmlsoap.org/soap/encoding/"})
_FACETS = ("enumeration", "pattern", "length", "minLength", "maxLength", "minInclusive",
           "maxInclusive", "minExclusive", "maxExclusive", "totalDigits", "fractionDigits",
           "whiteSpace")
MAX_DEPTH = 40


class Declared(Protocol):
    file: str
    document: Document
    node: Node


@dataclass(eq=False)
class Component:
    key: SchemaKey
    space: str
    namespace: str
    name: str
    node: Node
    document: Document
    file: str
    group: str


def documentation(node: Node) -> str:
    texts = [d.all_text() for a in node.elements(XSD_NS, "annotation")
             for d in a.elements(XSD_NS, "documentation")]
    return " ".join(t for t in texts if t)


class Index:
    """Every global component of every XSD in the input, also those inside a WSDL."""

    def __init__(self, parsed: Parsed, files: set[str]):
        self.parsed = parsed
        self.files = files  # every XSD and WSDL of the input, by name
        self.components: list[Component] = []
        self._named: dict[tuple[str, str, str], list[Component]] = {}
        self._links: dict[str, set[str]] = {}
        self._keys: set[SchemaKey] = set()
        self._reached: dict[str, set[str]] = {}

    def add_schema(self, document: Document, node: Node, file: str, group: str) -> list[str]:
        """Take one `xs:schema` element. Returns the source of what is not a component."""
        namespace = node.attributes.get("targetNamespace", "")
        outside: list[str] = []
        for child in node.children:
            if child.namespace != XSD_NS:
                raise SpecError(f"{file}: unknown top-level element {child.raw!r} in the schema")
            if child.local in ("redefine", "override") and child.elements(
                    XSD_NS, *SPACES):
                raise SpecError(f"{file}: xs:{child.local} that redeclares components is not read")
            if child.local in _OUTSIDE:
                location = child.attributes.get("schemaLocation")
                if location:
                    self.link(file, location, child.attributes.get("namespace"))
                outside.append(document.source(child))
                continue
            space = SPACES.get(child.local)
            name = child.attributes.get("name")
            if space is None or not name:
                raise SpecError(f"{file}: a top-level xs:{child.local} is not a named component")
            key = SchemaKey(file, f"{space}:{{{namespace}}}{name}")
            component = Component(key, space, namespace, name, child, document, file, group)
            if key in self._keys:
                raise SpecError(f"{file}: xs:{child.local} {name!r} is declared twice")
            self._keys.add(key)
            self._named.setdefault((space, namespace, name), []).append(component)
            self.components.append(component)
        return outside

    def link(self, file: str, location: str, namespace: str | None) -> None:
        """`file` includes or imports the file at `location`. Nothing is fetched, so a location
        outside the input is unparsed, unless it imports a built-in namespace."""
        target = posixpath.normpath(posixpath.join(posixpath.dirname(file), unquote(location)))
        if target in self.files:
            self._links.setdefault(file, set()).add(target)
        elif namespace not in _BUILTIN:
            self.parsed.unparsed.append(
                f"{file}: the include or import of {location!r} leaves the input: put that file "
                "in the folder and refer to it by a relative path")

    def reachable(self, file: str) -> set[str]:
        """The files that `file` includes or imports, and itself. Every schema is added first."""
        seen = self._reached.get(file)
        if seen is None:
            seen = self._reached[file] = {file}
            pending = [file]
            while pending:
                for linked in self._links.get(pending.pop(), ()):
                    if linked not in seen:
                        seen.add(linked)
                        pending.append(linked)
        return seen

    def find(self, space: str, node: Node, value: str, file: str) -> Component | None:
        """The component a QName names, or None for a built-in type."""
        namespace, local = node.qname(value)
        if namespace in _BUILTIN:
            return None
        found = self._named.get((space, namespace, local), [])
        if not found and namespace:
            # A schema without a target namespace takes the namespace of the one including it.
            found = [c for c in self._named.get((space, "", local), [])
                     if c.file in self.reachable(file)]
        return self.nearest(found, file, f"{space} {value!r}")

    def nearest[D: Declared](self, found: list[D], file: str, what: str) -> D:
        """The declaration of one name that `file` means: its own, else one that it includes or
        imports, else the only one, or one of identical copies."""
        for among in ({file}, self.reachable(file)):
            near = [d for d in found if d.file in among]
            if len(near) == 1:
                return near[0]
        if len({d.document.source(d.node) for d in found}) == 1:
            return found[0]
        if not found:
            raise SpecError(f"{what} is not declared in the input")
        raise SpecError(f"{what} is declared in several files and none of them is included here: "
                        + ", ".join(sorted({d.file for d in found})))

    def type_text(self, space: str, node: Node, value: str, file: str) -> TypeText:
        found = self.find(space, node, value, file)
        return (found.key,) if found else (value,)

    def references(self, component: Component) -> list[SchemaKey]:
        found: list[SchemaKey] = []
        for node in [component.node, *component.node.walk()]:
            if node.namespace != XSD_NS or node.local in ("documentation", "appinfo"):
                continue
            wanted: list[tuple[str, str]] = []
            for attribute in ("type", "base", "itemType"):
                if attribute in node.attributes:
                    wanted.append(("type", node.attributes[attribute]))
            wanted += [("type", v) for v in node.attributes.get("memberTypes", "").split()]
            wanted += [("element", v)
                       for v in node.attributes.get("substitutionGroup", "").split()]
            if "ref" in node.attributes and node.local in SPACES:
                wanted.append((SPACES[node.local], node.attributes["ref"]))
            for space, value in wanted:
                target = self.find(space, node, value, component.file)
                if target and target.key != component.key:
                    found.append(target.key)
        return list(dict.fromkeys(found))

    # -- rows --------------------------------------------------------------------------------

    def _simple(self, node: Node, file: str) -> tuple[TypeText, list[str]]:
        """(type, constraints) of an inline simple type."""
        for restriction in node.elements(XSD_NS, "restriction"):
            base = restriction.attributes.get("base")
            kind = self.type_text("type", restriction, base, file) if base else ("anyType",)
            facets: dict[str, list[str]] = {}
            for facet in restriction.elements(XSD_NS, *_FACETS):
                facets.setdefault(facet.local, []).append(facet.attributes.get("value", ""))
            return kind, [f"{name}: {', '.join(values)}" for name, values in facets.items()]
        for listing in node.elements(XSD_NS, "list"):
            item = listing.attributes.get("itemType")
            return ("list of ", *(self.type_text("type", listing, item, file)
                                  if item else ("anonymous type",))), []
        for union in node.elements(XSD_NS, "union"):
            parts: list[str | SchemaKey] = ["union of"]
            for member in union.attributes.get("memberTypes", "").split():
                parts += [" ", *self.type_text("type", union, member, file)]
            return tuple(parts), []
        return ("anyType",), []

    def _field(self, node: Node, file: str, prefix: str, choice: bool, depth: int) -> list[Row]:
        attribute = node.local == "attribute"
        reference = node.attributes.get("ref")
        name = node.attributes.get("name") or (reference or "").rpartition(":")[2]
        if not name:
            raise SpecError(f"{file}: xs:{node.local} has neither a name nor a ref")
        constraints = [f"{key}: {node.attributes[key]}"
                       for key in ("default", "fixed", "nillable", "form")
                       if key in node.attributes]
        if attribute:
            required = node.attributes.get("use") == "required"
            cardinality = "1" if required else "0" if node.attributes.get("use") == "prohibited" \
                else "0..1"
        else:
            least = node.attributes.get("minOccurs", "1")
            most = node.attributes.get("maxOccurs", "1")
            required = least != "0" and not choice
            cardinality = f"{least}..{most}"
            if choice:
                constraints.append("one of a choice")
        nested: list[Node] = []
        if reference:
            kind = self.type_text(node.local, node, reference, file)
        elif "type" in node.attributes:
            kind = self.type_text("type", node, node.attributes["type"], file)
        elif node.elements(XSD_NS, "simpleType"):
            kind, facets = self._simple(node.elements(XSD_NS, "simpleType")[0], file)
            constraints += facets
        elif node.elements(XSD_NS, "complexType"):
            kind, nested = ("complex type",), node.elements(XSD_NS, "complexType")
        else:
            kind = ("anyType",)
        shown = f"{prefix}{'@' if attribute else ''}{name}"
        rows = [Row((shown, kind, "yes" if required else "no", cardinality,
                     "; ".join(constraints), documentation(node)))]
        for inner in nested:
            rows += self.rows(inner, file, f"{shown}.", False, depth + 1)
        return rows

    def rows(self, node: Node, file: str, prefix: str = "", choice: bool = False,
             depth: int = 0) -> list[Row]:
        """The fields below `node`: every element and attribute, in the order written."""
        if depth > MAX_DEPTH:
            raise SpecError(f"{file}: the schema nests deeper than {MAX_DEPTH} levels")
        rows: list[Row] = []
        for child in node.children:
            if child.namespace != XSD_NS or child.local == "annotation":
                continue
            kind = child.local
            if kind in ("element", "attribute"):
                rows += self._field(child, file, prefix, choice, depth)
            elif kind in ("group", "attributeGroup") and "ref" in child.attributes:
                target = self.type_text(kind, child, child.attributes["ref"], file)
                rows.append(Row((f"{prefix}({kind})", target, "",
                                 f"{child.attributes.get('minOccurs', '1')}.."
                                 f"{child.attributes.get('maxOccurs', '1')}"
                                 if kind == "group" else "", "", documentation(child))))
            elif kind in ("any", "anyAttribute"):
                rows.append(Row((f"{prefix}({kind})", ("any",), "", "",
                                 child.attributes.get("namespace", ""), documentation(child))))
            else:
                if kind in ("extension", "restriction") and "base" in child.attributes:
                    base = self.type_text("type", child, child.attributes["base"], file)
                    rows.append(Row((f"{prefix}(base: {kind})", base, "", "", "", "")))
                rows += self.rows(child, file, prefix, choice or kind == "choice", depth + 1)
        return rows

    def schema(self, component: Component) -> Schema:
        node, file = component.node, component.file
        tables: list[Table] = []
        context: list[str | TypeText] = [f"Component: xs:{node.local}"]
        if component.namespace:
            context.append(f"Target namespace: {component.namespace}")
        if node.local == "simpleType":
            kind, facets = self._simple(node, file)
            tables.append(Table("Restriction", ("Base", "Constraints"),
                                [Row((kind, "; ".join(facets)))]))
        else:
            rows: list[Row] = []
            if node.local in ("element", "attribute"):
                for attribute in ("type", "substitutionGroup"):
                    if attribute in node.attributes:
                        space = "type" if attribute == "type" else "element"
                        target = self.type_text(space, node, node.attributes[attribute], file)
                        context.append((f"{attribute}: ", *target))
                for simple in node.elements(XSD_NS, "simpleType"):
                    kind, facets = self._simple(simple, file)
                    tables.append(Table("Restriction", ("Base", "Constraints"),
                                        [Row((kind, "; ".join(facets)))]))
                for inner in node.elements(XSD_NS, "complexType"):
                    rows += self.rows(inner, file)
            else:
                rows = self.rows(node, file)
            if rows:
                tables.append(Table("Fields", COLUMNS, rows))
        declared = " ".join(f'xmlns{":" + p if p else ""}="{uri}"'
                            for p, uri in sorted(node.namespaces.items()))
        context.append(f"Namespaces in scope: {declared}")
        return Schema(
            key=component.key, group=component.group, name=component.name,
            type_label=node.local, description=documentation(node), tables=tables, blocks=[],
            source=component.document.source(node), source_language="xml",
            refs=self.references(component), file=file, context=context)

    def build(self) -> None:
        for component in self.components:
            try:
                self.parsed.add_schema(self.schema(component))
            except SpecError as error:
                self.parsed.unparsed.append(
                    f"{component.file}: {component.node.local} {component.name}: {error}")


def read_file(index: Index, data: bytes, file: str, group: str) -> None:
    document = Document(data)
    root = document.root
    outside = index.add_schema(document, root, file, group)
    namespace = root.attributes.get("targetNamespace", "")
    index.parsed.specs.append(Spec(
        group, group, documentation(root),
        document.shell(root, outside), "xml", file,
        [f"Target namespace: {namespace or '(none)'}"]))
