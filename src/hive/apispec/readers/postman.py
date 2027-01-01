"""Postman collections (v2): one module for each folder, one operation for each request.

An environment holds no request. It gives a specification record of its variables.
"""
from __future__ import annotations

from typing import Any

from hive.apispec.model import (
    DOCUMENTED,
    NO_BODY,
    Block,
    Operation,
    Parsed,
    Row,
    SourceDocument,
    Spec,
    SpecError,
    Table,
)
from hive.apispec.readers.jsonschema import dump

ROOT_MODULE = "requests"
_LANGUAGES = frozenset({"json", "xml", "html", "javascript", "text"})


def _text(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("content")
    return value if isinstance(value, str) else ""


def _entries(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def raw_url(url: Any) -> str:
    if isinstance(url, str):
        return url
    if not isinstance(url, dict):
        raise SpecError("the request has no URL")
    if isinstance(url.get("raw"), str):
        return url["raw"]
    host, path = url.get("host", []), url.get("path", [])
    host = ".".join(host) if isinstance(host, list) else str(host)
    if isinstance(path, list):
        path = "/".join(str(p.get("value", "")) if isinstance(p, dict) else str(p) for p in path)
    protocol = f"{url['protocol']}://" if url.get("protocol") else ""
    return f"{protocol}{host}/{path}" if path else f"{protocol}{host}"


class Reader:
    def __init__(self, parsed: Parsed, document: SourceDocument):
        self.parsed, self.document = parsed, document
        self.names: set[str] = set()

    def operation(self, module: str, folders: list[str], item: dict[str, Any]) -> Operation:
        request = item["request"]
        if isinstance(request, str):
            request = {"method": "GET", "url": request}
        if not isinstance(request, dict):
            raise SpecError("the request is neither an object nor a URL")
        method = str(request.get("method") or "GET").upper()
        url = request.get("url")
        path = raw_url(url).split("?", 1)[0] or "/"
        name = str(item.get("name") or path)
        rows = []
        if isinstance(url, dict):
            for place, listed in (("query", url.get("query")), ("path", url.get("variable"))):
                rows += [Row((str(e.get("key", "")), place, str(e.get("value", "")),
                              _text(e.get("description")), "yes" if e.get("disabled") else ""))
                         for e in _entries(listed)]
        rows += [Row((str(e.get("key", "")), "header", str(e.get("value", "")),
                      _text(e.get("description")), "yes" if e.get("disabled") else ""))
                 for e in _entries(request.get("header"))]
        tables, blocks, notes = [], [], []
        if rows:
            tables.append(Table("Parameters", ("Name", "In", "Value", "Description", "Disabled"),
                                rows))
        label = NO_BODY
        body = request.get("body")
        if isinstance(body, dict) and body.get("mode"):
            mode = body["mode"]
            label = DOCUMENTED
            notes.append(f"Request body mode: {mode}")
            if mode == "raw" and isinstance(body.get("raw"), str):
                options = body.get("options")
                language = str((options or {}).get("raw", {}).get("language", "")) \
                    if isinstance(options, dict) else ""
                blocks.append(Block("Request body", language if language in _LANGUAGES else "text",
                                    body["raw"]))
            elif mode in ("urlencoded", "formdata"):
                tables.append(Table("Request body fields", ("Name", "Type", "Value", "Description"), [
                    Row((str(e.get("key", "")), str(e.get("type", "text")),
                         str(e.get("value", e.get("src", ""))), _text(e.get("description"))))
                    for e in _entries(body.get(mode))]))
            elif mode == "graphql" and isinstance(body.get("graphql"), dict):
                blocks.append(Block("GraphQL query", "graphql",
                                    str(body["graphql"].get("query", ""))))
        auth = request.get("auth")
        if isinstance(auth, dict) and auth.get("type"):
            notes.append(f"Authorization: {auth['type']}")
        examples = _entries(item.get("response"))
        if examples:
            tables.append(Table("Responses", ("Code", "Name", "Status"), [
                Row((str(e.get("code", "")), str(e.get("name", "")), str(e.get("status", ""))))
                for e in examples]))
        description = _text(request.get("description")) or _text(item.get("description"))
        gaps = [] if description else ["no-description"]
        if not examples:
            gaps.append("no-example")
        return Operation(
            group=self.document.group, module=module, method=method, path=path,
            operation_id=name, summary=name, description=description, tags=folders,
            deprecated=False, request_body=label, notes=notes, tables=tables, blocks=blocks,
            source={"folder": folders, "item": item}, source_language="json", refs=[],
            gaps=gaps, file=self.document.name)

    def _module(self, folders: list[str], description: str, source: Any):
        base = " / ".join(folders) or ROOT_MODULE
        if self.document.module:
            base = self.document.module
            title = self.document.module_title or base
            return self.parsed.module(self.document.group, base, title, description,
                                      self.document.name, source)
        name, number = base, 1
        while name in self.names:
            number += 1
            name = f"{base} ({number})"
        self.names.add(name)
        return self.parsed.module(self.document.group, name, name, description,
                                  self.document.name, source)

    def folder(self, folders: list[str], items: Any, description: str, source: Any) -> None:
        if not isinstance(items, list):
            raise SpecError(f"folder {' / '.join(folders) or '(root)'}: item is not a list")
        requests = []
        children = []
        for number, item in enumerate(items):
            if isinstance(item, dict) and "request" in item:
                requests.append(item)
            elif isinstance(item, dict) and isinstance(item.get("item"), list):
                children.append(item)
            else:
                self.parsed.unparsed.append(
                    f"{self.document.name}: entry {number} of folder "
                    f"{' / '.join(folders) or '(root)'} is neither a request nor a folder")
        module = None
        if requests or folders:
            module = self._module(folders, description, source)
        for item in requests:
            try:
                assert module is not None
                module.operations.append(self.operation(module.name, folders, item))
            except (SpecError, AttributeError, TypeError, ValueError) as error:
                self.parsed.unparsed.append(
                    f"{self.document.name}: request {item.get('name')!r}: {error}")
        for child in children:
            self.folder([*folders, str(child.get("name") or "folder")], child["item"],
                        _text(child.get("description")),
                        {k: v for k, v in child.items() if k != "item"})

    def read(self) -> None:
        content = self.document.content
        info = content.get("info")
        if not isinstance(info, dict):
            raise SpecError("the collection has no info")
        self.folder([], content.get("item"), "", None)
        rest = {k: v for k, v in content.items() if k != "item"}
        self.parsed.specs.append(Spec(
            self.document.group, str(info.get("name") or self.document.group),
            _text(info.get("description")), rest, "json", self.document.name,
            [f"Postman collection schema: {info.get('schema')}"]))


def read(parsed: Parsed, documents: list[SourceDocument]) -> None:
    for document in documents:
        try:
            Reader(parsed, document).read()
        except (SpecError, AttributeError, TypeError, ValueError) as error:
            parsed.unparsed.append(f"{document.name}: {error}")


def read_environment(parsed: Parsed, document: SourceDocument) -> None:
    """An environment as it arrives here, without the values that were left out as secrets."""
    content = document.content
    values = content.get("values")
    if not isinstance(values, list) or not all(
            isinstance(v, dict) and isinstance(v.get("key"), str) for v in values):
        parsed.unparsed.append(f"{document.name}: the values are not a list of named variables")
        return
    context = ["Postman environment: its variables"]
    context += [f"Variable `{v['key']}`, type `{v.get('type') or 'not stated'}`, value "
                f"`{'none' if v.get('value') in (None, '') else v['value']}`" for v in values]
    parsed.specs.append(Spec(
        document.group, str(content.get("name") or document.group), "", content, "json",
        document.name, context))


__all__ = ["ROOT_MODULE", "dump", "raw_url", "read", "read_environment"]
