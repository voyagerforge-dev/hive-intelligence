"""One handler for each kind of technical file. The catch-all is the router's own answer."""
from __future__ import annotations

from hive.ingest.handlers.api import ApiHandler
from hive.ingest.handlers.archive import ArchiveHandler
from hive.ingest.handlers.dbobject import DbObjectHandler
from hive.ingest.handlers.diagram import DiagramHandler
from hive.ingest.handlers.document import DocumentHandler
from hive.ingest.handlers.mapping import MappingHandler
from hive.ingest.handlers.media import MediaHandler
from hive.ingest.handlers.table import TableHandler
from hive.ingest.handlers.template import TemplateHandler
from hive.ingest.handlers.xml_schema import XmlSchemaHandler
from hive.ingest.registry import Registry

_HANDLERS = (
    DocumentHandler, MappingHandler, TableHandler, DiagramHandler, ApiHandler,
    XmlSchemaHandler, DbObjectHandler, TemplateHandler, ArchiveHandler, MediaHandler,
)
HANDLER_KINDS = tuple(handler.name for handler in _HANDLERS)


def default_registry() -> Registry:
    return Registry([handler() for handler in _HANDLERS])
