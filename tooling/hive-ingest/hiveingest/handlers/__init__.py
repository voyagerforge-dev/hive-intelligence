"""One handler for each kind of technical file. The catch-all is the router's own answer."""
from __future__ import annotations

from hiveingest.handlers.api import ApiHandler
from hiveingest.handlers.archive import ArchiveHandler
from hiveingest.handlers.dbobject import DbObjectHandler
from hiveingest.handlers.diagram import DiagramHandler
from hiveingest.handlers.document import DocumentHandler
from hiveingest.handlers.mapping import MappingHandler
from hiveingest.handlers.media import MediaHandler
from hiveingest.handlers.table import TableHandler
from hiveingest.handlers.template import TemplateHandler
from hiveingest.handlers.xml_schema import XmlSchemaHandler
from hiveingest.registry import Registry

_HANDLERS = (
    DocumentHandler, MappingHandler, TableHandler, DiagramHandler, ApiHandler,
    XmlSchemaHandler, DbObjectHandler, TemplateHandler, ArchiveHandler, MediaHandler,
)
HANDLER_KINDS = tuple(handler.name for handler in _HANDLERS)


def default_registry() -> Registry:
    return Registry([handler() for handler in _HANDLERS])
