"""Read specification files: bytes, JSON, YAML, and the format each file has.

Every file of the input folder gets an answer: a specification, a skip with a reason, or a
failure. A file whose extension promises a specification and that cannot be parsed is a
failure, because its content would be lost without a word.
"""
from __future__ import annotations

import gzip
import json
import os
import re
import xml.parsers.expat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from hive.apispec.model import SourceDocument, SpecError

# A specification larger than this after decompression is refused, not read into memory.
MAX_BYTES = 256 * 1024 * 1024
# A YAML document whose aliases expand beyond this many values is a bomb, not a specification.
MAX_YAML_VALUES = 5_000_000

JSON_EXTENSIONS = (".json",)
YAML_EXTENSIONS = (".yaml", ".yml")
XML_EXTENSIONS = (".xsd", ".wsdl", ".xml")

XSD_NS = "http://www.w3.org/2001/XMLSchema"
WSDL11_NS = "http://schemas.xmlsoap.org/wsdl/"
WSDL20_NS = "http://www.w3.org/ns/wsdl"
POSTMAN_SCHEMA = re.compile(r"schema\.(?:get)?postman\.com")


def extension(name: str) -> str:
    """The extension that names the format, looking through a `.gz` suffix."""
    return os.path.splitext(name.lower().removesuffix(".gz"))[1]


def stem(name: str) -> str:
    base = name.rsplit("/", 1)[-1]
    if base.lower().endswith(".gz"):
        base = base[:-3]
    return os.path.splitext(base)[0] or base


def read_bytes(path: Path) -> bytes:
    try:
        if path.name.lower().endswith(".gz"):
            with gzip.open(path, "rb") as handle:
                data = handle.read(MAX_BYTES + 1)
        else:
            with path.open("rb") as handle:
                data = handle.read(MAX_BYTES + 1)
    except (OSError, EOFError) as error:
        raise SpecError(f"cannot read the file: {error}") from error
    if len(data) > MAX_BYTES:
        raise SpecError(f"the file is larger than {MAX_BYTES} bytes")
    return data


def decode(data: bytes) -> str:
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    try:
        return data.decode(encoding)
    except UnicodeDecodeError as error:
        raise SpecError(f"the file is not {encoding} text: {error}") from error


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise SpecError(f"the key {key!r} occurs twice in one object, so one value would "
                            "be lost")
        out[key] = value
    return out


def parse_json(text: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_unique_object)
    except SpecError:
        raise
    except (ValueError, RecursionError) as error:
        raise SpecError(f"invalid JSON: {str(error)[:200]}") from error


_Base: Any = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


class _Loader(_Base):  # type: ignore[misc,valid-type]
    """YAML 1.2 core scalars, which is what OpenAPI asks for.

    YAML 1.1 reads `on` and `yes` as booleans and a bare date as a date object. Neither has a
    place in a specification, and both would change the text a record holds.
    """


_Loader.yaml_implicit_resolvers = {
    first: [(tag, pattern) for tag, pattern in resolvers
            if tag.rsplit(":", 1)[-1] not in {"bool", "int", "float", "timestamp"}]
    for first, resolvers in _Base.yaml_implicit_resolvers.items()
}
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:bool", re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"))
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:int", re.compile(r"^(?:[-+]?(?:0|[1-9][0-9]*))$"), list("-+0123456789"))
_Loader.add_implicit_resolver(
    "tag:yaml.org,2002:float",
    re.compile(r"^[-+]?(?:(?:[0-9]+\.[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?|[0-9]+[eE][-+]?[0-9]+)$"),
    list("-+0123456789."))


def _plain(value: Any, budget: list[int], seen: set[int]) -> Any:
    """The value as JSON would hold it: string keys, no alias sharing, no recursion."""
    budget[0] -= 1
    if budget[0] < 0:
        raise SpecError("the YAML aliases expand without a sensible bound")
    if isinstance(value, dict | list):
        if id(value) in seen:
            raise SpecError("the YAML document refers to itself")
        seen.add(id(value))
        try:
            if isinstance(value, list):
                return [_plain(item, budget, seen) for item in value]
            out: dict[str, Any] = {}
            for key, item in value.items():
                text = key if isinstance(key, str) else json.dumps(key)
                if text in out:
                    raise SpecError(f"the key {text!r} occurs twice in one mapping")
                out[text] = _plain(item, budget, seen)
            return out
        finally:
            seen.discard(id(value))
    if value is None or isinstance(value, str | bool | int | float):
        return value
    raise SpecError(f"the YAML value of type {type(value).__name__} has no JSON form")


def parse_yaml(text: str) -> list[Any]:
    """Every document of a YAML stream."""
    try:
        documents = list(yaml.load_all(text, Loader=_Loader))
    except yaml.MarkedYAMLError as error:
        mark = error.problem_mark
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise SpecError(f"invalid YAML: {str(error.problem)[:200]}{where}") from error
    except (yaml.YAMLError, ValueError, TypeError, RecursionError) as error:
        raise SpecError(f"invalid YAML: {str(error)[:200]}") from error
    budget = [MAX_YAML_VALUES]
    return [_plain(document, budget, set()) for document in documents]


def xml_root(data: bytes) -> tuple[str, str]:
    """(namespace, local name) of the root element. The whole document must be well formed."""
    parser = xml.parsers.expat.ParserCreate(namespace_separator="}")
    root: list[str] = []

    def start(name: str, _attributes: dict[str, str]) -> None:
        if not root:
            root.append(name)

    def doctype(*_args: object) -> None:
        raise SpecError("the XML file declares a DOCTYPE, which is not read")

    parser.StartElementHandler = start
    parser.StartDoctypeDeclHandler = doctype
    try:
        parser.Parse(data, True)
    except xml.parsers.expat.ExpatError as error:
        raise SpecError(f"invalid XML: {error}") from error
    namespace, _, local = root[0].rpartition("}")
    return namespace, local


def is_environment(value: Any) -> bool:
    """A Postman environment or globals file."""
    return isinstance(value, dict) and "_postman_variable_scope" in value


def classify_value(value: Any) -> tuple[str | None, str]:
    """(format, reason). The format is None when the value is not a specification."""
    if not isinstance(value, dict):
        return None, "no specification marker: the top level is not an object"
    swagger = value.get("swagger")
    if isinstance(swagger, str | int | float):
        raise SpecError(f"Swagger {swagger} is not read: convert the file to OpenAPI 3")
    version = value.get("openapi")
    if version is not None:
        if not str(version).startswith("3."):
            raise SpecError(f"OpenAPI version {version!r} is not read: only 3.x is")
        return "openapi", ""
    info = value.get("info")
    schema = info.get("schema") if isinstance(info, dict) else None
    if isinstance(schema, str) and POSTMAN_SCHEMA.search(schema):
        return "postman", ""
    if is_environment(value):
        return "postman-environment", ""
    declared = value.get("$schema")
    if isinstance(declared, str) and "json-schema.org" in declared:
        return "json-schema", ""
    return None, "no specification marker"


def classify_xml(data: bytes) -> tuple[str | None, str]:
    namespace, local = xml_root(data)
    if (namespace, local) == (XSD_NS, "schema"):
        return "xsd", ""
    if (namespace, local) in {(WSDL11_NS, "definitions"), (WSDL20_NS, "description")}:
        return "wsdl", ""
    return None, f"XML with root element {local!r}: neither XSD nor WSDL"


def read_file(path: Path, name: str, expected: str | None = None) -> tuple[str | None, Any, str]:
    """(format, content, skip reason) of one file.

    `expected` is a format that a caller has already proven from the content, as hive-ingest
    does. The file is then read as that format whatever its extension says.
    """
    ext = extension(name)
    if expected in ("xsd", "wsdl") or (expected is None and ext in XML_EXTENSIONS):
        data = read_bytes(path)
        found, reason = classify_xml(data)
        if found is None:
            if ext in (".xsd", ".wsdl") or expected:
                raise SpecError(reason)
            return None, None, reason
        return found, data, ""
    if expected is None and ext not in JSON_EXTENSIONS + YAML_EXTENSIONS:
        return None, None, f"extension {ext or '(none)'} is not a specification extension"
    text = decode(read_bytes(path))
    if ext in YAML_EXTENSIONS or (ext not in JSON_EXTENSIONS
                                  and not text.lstrip().startswith(("{", "["))):
        documents = parse_yaml(text)
        found_any = [(classify_value(d), d) for d in documents]
        specs = [(f, d) for (f, _), d in found_any if f]
        if specs and len(documents) > 1:
            raise SpecError("a YAML stream with several documents holds a specification: "
                            "put each specification in its own file")
        if specs:
            return specs[0][0], specs[0][1], ""
        reason = found_any[0][0][1] if found_any else "empty YAML stream"
        value: Any = documents[0] if len(documents) == 1 else None
    else:
        value = parse_json(text)
        found, reason = classify_value(value)
        if found:
            return found, value, ""
    if expected:
        raise SpecError(f"expected {expected}, but the content shows {reason}")
    return None, value, reason


@dataclass
class Input:
    """What a folder, or a list of files, holds."""

    documents: list[SourceDocument] = field(default_factory=list)
    # name -> parsed value of every file that is not a specification itself, for `$ref`s
    others: dict[str, Any] = field(default_factory=dict)
    skipped: dict[str, str] = field(default_factory=dict)
    unparsed: list[str] = field(default_factory=list)
    files: int = 0


_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def group_name(name: str, taken: set[str]) -> str:
    """A group for one file: its stem, made longer by its directory when two files share it."""
    parts = name.split("/")[:-1] + [stem(name)]
    for depth in range(1, len(parts) + 1):
        candidate = _UNSAFE.sub("-", "-".join(parts[-depth:])).strip("-.") or "spec"
        if candidate.lower() not in taken:
            taken.add(candidate.lower())
            return candidate
    number = 2
    while f"{candidate}-{number}".lower() in taken:
        number += 1
    taken.add(f"{candidate}-{number}".lower())
    return f"{candidate}-{number}"


def walk(root: Path) -> list[str]:
    """Every file under `root`, relative and sorted. A link is listed and never followed."""
    out: list[str] = []

    def fail(error: OSError) -> None:
        raise SpecError(f"cannot list {error.filename}: {error.strerror}")

    for directory, folders, files in os.walk(root, onerror=fail):
        base = Path(directory)
        linked = [f for f in folders if (base / f).is_symlink()]
        out.extend((base / name).relative_to(root).as_posix() for name in files + linked)
    return sorted(out)


def load_files(root: Path, files: list[tuple[str, str | None]]) -> Input:
    """Read `files`, each a path relative to `root` with the format a caller proved, or None."""
    found = Input(files=len(files))
    taken: set[str] = set()
    for name, expected in files:
        path = root / name
        if path.is_symlink() or not path.is_file():
            found.skipped[name] = "not a regular file: links are not followed"
            continue
        try:
            kind, content, reason = read_file(path, name, expected)
        except SpecError as error:
            found.unparsed.append(f"{name}: {error}")
            continue
        if kind is None:
            found.skipped[name] = reason
            if content is not None:
                found.others[name] = content
            continue
        found.documents.append(SourceDocument(name, kind, content, group_name(name, taken)))
    return found


def load_folder(root: Path) -> Input:
    return load_files(root, [(name, None) for name in walk(root)])
