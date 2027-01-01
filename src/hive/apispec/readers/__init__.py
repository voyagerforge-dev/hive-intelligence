"""Hand every document to the reader of its format."""
from __future__ import annotations

from typing import Any

from hive.apispec.model import FORMATS, Parsed, SourceDocument
from hive.apispec.readers import callouts, openapi, postman, wsdl, xsd


def read(documents: list[SourceDocument], others: dict[str, Any]) -> Parsed:
    """The neutral model of the input."""
    parsed = Parsed()
    by_format: dict[str, list[SourceDocument]] = {name: [] for name in FORMATS}
    names: set[str] = set()
    for document in documents:
        if document.format not in by_format:
            parsed.unparsed.append(f"{document.name}: unknown format {document.format!r}")
        elif document.name in names:
            parsed.unparsed.append(f"{document.name}: two documents have this name")
        else:
            names.add(document.name)
            by_format[document.format].append(document)
    openapi.read(parsed, by_format["openapi"] + by_format["json-schema"], others)
    index = xsd.Index(parsed, {d.name for d in by_format["xsd"] + by_format["wsdl"]})
    for document in by_format["xsd"]:
        try:
            xsd.read_file(index, document.content, document.name, document.group)
        except ValueError as error:
            parsed.unparsed.append(f"{document.name}: {error}")
    services = wsdl.Reader(parsed, index, by_format["wsdl"])
    index.build()
    services.read()
    postman.read(parsed, by_format["postman"])
    for document in by_format["postman-environment"]:
        postman.read_environment(parsed, document)
    for document in by_format["callouts"]:
        callouts.read(parsed, document)
    return parsed
