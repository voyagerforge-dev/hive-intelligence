"""What the Knowledge and Ask pages show, read from the corpus for one scope.

A scope is the client folders a page may read: the project's own on a project page, every
member project's on a workspace page. The caller takes them from the signed-in person's
memberships, never from the request, and shared cards and records are in every scope.
Drafts and pending notes are not reviewed, so no page lists or shows them.
"""

import logging
from collections.abc import Sequence
from datetime import date
from pathlib import Path

from hive.core.corpus import UNREADABLE, split_card
from hive.gen.links import extract_typed_links
from hive.gen.records import DOC, RecordError, parse_id
from hive.serve import assets, dbobjects, records, resolver, tools
from hive.serve.candidates import search_candidates
from hive.serve.record_bridge import available_card_records
from hive.serve.retrieval import Corpus, may_read
from hive.serve.search_index import load_cards

LOG = logging.getLogger(__name__)

PAGE = 50
KIND_NAMES = {"concept": "Concept", "correction": "Correction", "memory": "Memory", "issue": "Issue",
              "dbobject": "Database object", "doc": "Document", "mapping": "Mapping",
              "table": "Table", "diagram": "Diagram"}
UNREVIEWED = {"not_approved", "invalid_status"}
NOT_CURRENT = {"ended": "This card has ended. Search no longer returns it.",
               "missing_end_date": "This card is replaced or retired. Search no longer returns it.",
               "not_yet_effective": "This card is not in effect yet.",
               "invalid_date": "This card's dates cannot be read. Search does not return it."}


def record_kind(cite: str) -> str:
    parsed = parse_id(cite)
    return KIND_NAMES.get(parsed.kind, "Record") if parsed else "Record"


def _rows(corpus: Corpus) -> list[dict]:
    return load_cards(corpus.concepts_dir, corpus.clients_dir, corpus.prebuilt)


def _exclusion(row: dict, today: date | None = None) -> str | None:
    """Why search would leave this card out, or None."""
    if row.get("type") == "correction":
        return None if row.get("status") == "approved" else "not_approved"
    excluded: list[tuple[dict, str]] = []
    search_candidates([row], client=row.get("client"), as_of=today, excluded=excluded)
    return excluded[0][1] if excluded else None


def cards(corpus: Corpus, scope: Sequence[str]) -> list[dict]:
    """Every current, reviewed card in the scope: project notes first, then shared, by title."""
    found = [row for row in _rows(corpus)
             if (row.get("client") in scope and row.get("type") in ("memory", "issue")
                 or row.get("client") is None and row.get("type") in ("concept", "correction"))
             and _exclusion(row) is None]
    return sorted(found, key=lambda row: (row.get("client") is None,
                                          str(row.get("title") or "").casefold(), row["id"]))


def database_objects(corpus: Corpus, after: str | None) -> dict:
    return tools.list_cards(corpus.concepts_dir, kind="dbobject", after=after, limit=PAGE)


def has_database_objects(corpus: Corpus) -> bool:
    return any(Path(corpus.concepts_dir).glob("*/db"))


def record_list(corpus: Corpus, scope: Sequence[str]) -> list[dict]:
    found = {}
    for client in (None, *scope):
        # Shared records are read once; each project then adds only its own.
        shared = corpus.records_dir if client is None else ""
        for row in records.listing(shared, corpus.clients_dir, client):
            found[row["client"], row["id"]] = row
    return sorted(found.values(), key=lambda row: (row["client"] is None, row["name"].casefold(),
                                                   row["id"]))


def search(corpus: Corpus, query: str, client: str | None) -> dict:
    """What `find_concepts` and `find_records` give an assistant that searches with `client`,
    shaped for the page."""
    hits = tools.find_concepts(corpus.concepts_dir, query, corpus.clients_dir, client=client,
                               records_dir=corpus.records_dir, prebuilt=corpus.prebuilt)
    found = records.find(corpus.records_dir, corpus.clients_dir, query, client=client,
                         prebuilt=corpus.prebuilt)
    kinds = {row["id"]: row.get("type") for row in _rows(corpus)}
    return {"cards": [{**hit, "type": kinds.get(hit["id"])} for hit in hits],
            "records": [{**row, "preview": _words(row.get("preview"))} for row in found]}


def _words(preview: object) -> object:
    """A preview of cells, or of a table too large to index by row, shown as words."""
    if not isinstance(preview, dict):
        return preview
    if preview.get("summary_only"):
        sheets = ", ".join(sheet["name"] for sheet in preview["sheets"] if sheet["name"])
        return f"{preview['row_count']:,} rows" + (f" in {sheets}" if sheets else "")
    return " · ".join(f"{name}: {value}" for name, value in preview.items())


def grouped_search(corpus: Corpus, query: str, scope: Sequence[str]) -> list[dict]:
    """The shared results, then what each project in the scope adds to them."""
    groups = [{"client": None, **search(corpus, query, None)}]
    for client in sorted(scope):
        hits = search(corpus, query, client)
        prefix = f"clients/{client}/"
        groups.append({"client": client,
                       "cards": [row for row in hits["cards"] if row["id"].startswith(prefix)],
                       "records": [row for row in hits["records"] if row.get("client") == client]})
    return groups


def search_database_objects(corpus: Corpus, query: str) -> list[dict]:
    return dbobjects.search(corpus.concepts_dir, query, limit=10, prebuilt=corpus.prebuilt)


def card(corpus: Corpus, card_id: str, client: str | None) -> dict | None:
    """One reviewed card with what hangs off it, or None when this scope has no such card."""
    scope = () if client is None else (client,)
    if "\x00" in card_id or not may_read(scope, card_id):
        return None
    path = resolver.card_path(corpus.concepts_dir, card_id, corpus.clients_dir)
    if path is None:
        return None
    rows = {row["id"]: row for row in _rows(corpus)}
    row = rows.get(card_id)
    # The body and the fields below only: the front matter also names who filed a note, which
    # the app shows nowhere without the contributor setting.
    try:
        fm, body = split_card(path.read_text(encoding="utf-8"))
    except UNREADABLE:
        return None
    if row is None:
        # A database object is read on demand and has no row of its own. Nothing else without
        # a row is a card: an index page, a log or a stray file under a client folder.
        if resolver.client_of_id(card_id) is not None or "db" not in card_id.split("/")[:-1]:
            return None
        row = {**fm, "id": card_id, "type": fm.get("type", "dbobject"), "client": None}
    reason = _exclusion(row)
    if reason in UNREVIEWED:
        return None

    def shown(other: str) -> dict | None:
        """The link to another card, when this scope may open it."""
        if not may_read(scope, other) or resolver.card_path(
                corpus.concepts_dir, other, corpus.clients_dir) is None:
            return None
        target = rows.get(other)
        if target is not None and _exclusion(target) in UNREVIEWED:
            return None
        return {"id": other, "title": (target or {}).get("title") or other}

    corrections = resolver.corrections_by_target(list(rows.values())).get(card_id, [])
    linked = {target for target, _, _ in extract_typed_links(fm)}
    sources = available_card_records(corpus.records_dir, corpus.clients_dir, fm,
                                     client=resolver.client_of_id(card_id))
    return {
        "id": card_id, "title": row.get("title") or card_id, "type": row.get("type"),
        "description": row.get("description"), "product": row.get("product"),
        "client": row.get("client"), "since": fm.get("since"), "until": fm.get("until"),
        "notice": NOT_CURRENT.get(reason or ""), "text": body.strip(),
        "sources": [str(item.get("ref")) for item in fm.get("sources") or []
                    if isinstance(item, dict) and item.get("ref")],
        "corrects": shown(str(fm["corrects"])) if fm.get("corrects") else None,
        "corrections": [link for other in corrections if (link := shown(other))],
        "related": [link for other in sorted(linked) if (link := shown(other))],
        "records": [{"id": item.cite, "kind": record_kind(item.cite), "client": item.client}
                    for item in sources],
        "assets": assets.available_card_assets(corpus.assets_dir, fm,
                                               client=resolver.client_of_id(card_id)),
    }


def record(corpus: Corpus, record_id: str, client: str | None, offset: int) -> dict | None:
    """One record or element as `get_record` returns it, or None when this scope has none."""
    if "\x00" in record_id:
        return None
    parsed = parse_id(record_id.strip())
    if parsed is None:
        return None
    whole_document = parsed.kind == DOC and parsed.anchor is None
    found = records.get(corpus.records_dir, corpus.clients_dir, record_id, client=client,
                        offset=offset, max_chars=corpus.max_chars,
                        mode="full" if whole_document else "auto", table_format="json")
    if not found.get("found"):
        return None
    if found.get("summary_only"):
        # The assistant's hint names the record's files; a page says what it shows instead.
        found["hint"] = ("This table is too large to show row by row. "
                         "Only its sheets and column names are shown.")
        found["header_names"] = records.header_names(found.get("headers"))
        found["sheets"] = [{**sheet, "header_names": records.header_names(sheet.get("headers"))}
                           for sheet in found.get("sheets") or []]
    # Only a section (its title) and a sheet (its name) come with words of their own.
    part = found.get("title") or found.get("name")
    if part is None and parsed.anchor:
        part = (f"Row {found['row']} of table {found['table']}" if found.get("type") == "row"
                else f"{str(found.get('type', 'part')).capitalize()} {parsed.anchor}")
    return {**found, "name": parsed.name, "kind": KIND_NAMES.get(parsed.kind, "Record"),
            "anchor": parsed.anchor, "part": part}


def asset(corpus: Corpus, asset_id: str, client: str | None) -> assets.LoadedAsset | None:
    owner = client if asset_id.startswith("clients/") else None
    if "\x00" in asset_id:
        return None
    try:
        return assets.load_asset(corpus.assets_dir, asset_id, client=owner)
    except (assets.AssetError, OSError):
        return None


def unreadable(error: RecordError) -> str:
    # The reason names server paths, so it goes to the log and not to the page.
    LOG.warning("Hive record cannot be read: %s", error)
    return "A record could not be read. The server log names it."
