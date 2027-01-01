"""XML samples. XSD and WSDL files are specifications, so the api handler takes them."""
from __future__ import annotations

from hive.ingest.handlers.base import FormatHandler


class XmlSchemaHandler(FormatHandler):
    name = "xml-schema"
    probable = frozenset({"xml"})
    why_probable = "an XML file that may be a sample of a schema, or something else"
