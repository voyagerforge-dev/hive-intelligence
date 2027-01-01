"""Which entries of a file ledger each extraction takes."""
from __future__ import annotations

from hive.ingest.handlers.document import DocumentHandler
from hive.ingest.handlers.mapping import MappingHandler
from hive.ingest.handlers.table import TableHandler
from hive.ingest.ledger import Entry
from hive.ingest.registry import AMBIGUOUS, CLAIMED

# The handlers whose records are made from spreadsheets, each of the kind that has its name.
SHEET_HANDLERS = {handler.name: handler for handler in (MappingHandler, TableHandler)}


def claimant(entry: Entry) -> str:
    """The handler of a file, also after its extraction failed and the catch-all holds it."""
    return str(entry.get("failed_handler") or entry["handler"])


def taken(entry: Entry) -> bool:
    """Whether a handler holds the file, also after its extraction failed."""
    return entry["state"] == CLAIMED or bool(entry.get("failed_handler"))


def extractable(entry: Entry) -> bool:
    """Whether the file becomes a document record."""
    return taken(entry) and claimant(entry) in DocumentHandler.extracts.get(
        str(entry["format"]), ())


def waiting_for_a_reader(entry: Entry) -> bool:
    """A document in a format that has no extraction yet. It stays listed as claimed."""
    return (taken(entry) and claimant(entry) == DocumentHandler.name and not extractable(entry))


def sheet_extractable(entry: Entry) -> bool:
    """Whether the file becomes a mapping record or a table record."""
    if not taken(entry):
        return False
    handler = SHEET_HANDLERS.get(claimant(entry))
    return handler is not None and str(entry["format"]) in handler.extracts


def waiting_for_a_sheet_reader(entry: Entry) -> bool:
    """A file of the mapping or table handler in a format that has no extraction yet."""
    return taken(entry) and claimant(entry) in SHEET_HANDLERS and not sheet_extractable(entry)


def waiting_for_a_sheet_decision(entry: Entry) -> bool:
    """A file that may be a mapping or a table and that no decision gave to a handler yet."""
    return (entry["state"] == AMBIGUOUS
            and bool(SHEET_HANDLERS.keys() & set(entry["candidates"])))  # type: ignore[call-overload]
