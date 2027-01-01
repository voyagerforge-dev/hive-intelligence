"""The corpus retrieval tools, served by `hive serve` and by Hive App.

This imports no ledger and no identity, so a host that serves neither takes on neither. A host
that knows who is calling passes `projects`, and every tool then answers only from the shared
corpus and from the client folders named for that caller.
"""
from __future__ import annotations

import functools
import logging
import threading
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import anyio
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ImageContent, TextContent

from hive.core.corpus import require_dir
from hive.core.mcp import refusals, tool_annotations
from hive.corpus.manifest import require_supported_schema
from hive.gen.records import require_shared_records
from hive.serve import assets, dbobjects, records, resolver, search_index, tools
from hive.serve.metrics import track_tool
from hive.serve.semantic import SemanticLayer

logger = logging.getLogger(__name__)

# The client folders one caller may read, from the host's own sign-in.
Projects = Callable[[Context], Awaitable[Collection[str]]]
NO_PROJECT = "Project not available to this account."


@dataclass(frozen=True)
class Corpus:
    """Corpus folders that passed their startup checks, and the bounds on one answer."""

    concepts_dir: Path
    clients_dir: str
    records_dir: str
    assets_dir: Path | None
    prebuilt: search_index.SearchIndex | None
    max_cards: int
    max_chars: int


def open_corpus(settings, *, prefix: str = "",
                prebuilt: search_index.SearchIndex | None = None) -> Corpus:
    """Check the corpus settings, refusing at startup rather than on the first tool call.

    `prefix` is what the host puts before a setting's name, so a refusal names the variable
    the operator actually set.
    """
    # An unset CONCEPTS_DIR is Path("."), which exists, so the catalogue used to be built
    # out of whatever markdown sat in the working directory and served as concept cards.
    cdir = require_dir(settings.concepts_dir, setting=f"{prefix}CONCEPTS_DIR",
                       what="the concept cards this server serves")
    require_supported_schema(settings.corpus_dir, cdir, setting=f"{prefix}CORPUS_DIR")
    # Client memory is optional: empty is off, and a path that is no folder is refused, because
    # every search would otherwise miss the client's cards and say nothing.
    cldir = settings.clients_dir.strip()
    if cldir:
        require_dir(cldir, setting=f"{prefix}CLIENTS_DIR",
                    what=f"client memory and client records (leave {prefix}CLIENTS_DIR empty to "
                         "do without them)")
    # Shared records are optional: empty is off, and a value that leads to no record is refused
    # rather than served as a corpus with no records.
    rdir = settings.records_dir
    try:
        require_shared_records(rdir, f"{prefix}RECORDS_DIR")
        # Visual assets are optional: empty is off, and a path that is not a directory or that
        # overlaps the corpus refuses at startup.
        adir = assets.require_assets_dir(
            settings.assets_dir, setting=f"{prefix}ASSETS_DIR",
            corpus_dirs={f"{prefix}CONCEPTS_DIR": cdir, f"{prefix}CLIENTS_DIR": cldir,
                         f"{prefix}RECORDS_DIR": rdir})
    except ValueError as error:
        raise SystemExit(str(error)) from None
    if prebuilt is None:
        prebuilt = search_index.require_index(settings.index_path, setting=f"{prefix}INDEX_PATH")
    return Corpus(cdir, cldir, rdir, adir, prebuilt, settings.max_cards, settings.max_chars)


def labels(title: str, *, read_only: bool, destructive: bool, idempotent: bool,
           open_world: bool) -> dict[str, Any]:
    return {"title": title,
            "annotations": tool_annotations(title, read_only=read_only, destructive=destructive,
                                            idempotent=idempotent, open_world=open_world)}


def read_only(title: str, *, open_world: bool = False) -> dict[str, Any]:
    return labels(title, read_only=True, destructive=False, idempotent=True,
                  open_world=open_world)


async def run_sync[**P, R](fn: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
    """Run a synchronous tool body on AnyIO's worker thread pool so it cannot block the loop.

    A ValueError from the body is a refusal of the caller's input (a bad date, an oversized
    asset).
    """
    with refusals(ValueError):
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))


def may_read(projects: Collection[str] | None, card_id: str) -> bool:
    """Whether a caller held to `projects` may read `card_id`. None holds the caller to nothing."""
    owner = resolver.client_of_id(card_id)
    return projects is None or owner is None or owner in projects


def warm_indexes(concepts_dir, clients_dir, records_dir,
                 prebuilt: search_index.SearchIndex | None = None) -> threading.Thread:
    """Build the concept index and shared record manifests in one background daemon thread.

    With a search index, check it against the folders instead, and build only what it cannot
    serve.

    Failures are logged and dropped so startup and `/healthz` never block or fail; a real
    corpus error is surfaced on the request path when a search runs. Client-scoped record
    manifests are not warmed, so they are not held in memory for the life of the server.
    """
    def run() -> None:
        stale = {"cards", "shared records"}
        if prebuilt is not None:
            try:
                stale = prebuilt.verify(concepts_dir, clients_dir, records_dir)
            except Exception:
                logger.exception("could not check the search index %s", prebuilt.path)
            if "database objects" in stale:
                dbobjects.warm(concepts_dir)
        if "cards" in stale:
            try:
                resolver.load_index(concepts_dir, clients_dir)
            except Exception:
                logger.exception("could not pre-build the concept index for %s", concepts_dir)
        if "shared records" in stale:
            try:
                records.warm_shared(records_dir)
            except Exception:
                logger.exception("could not pre-build the shared record index for %s",
                                 records_dir)

    thread = threading.Thread(target=run, name="indexes-warm", daemon=True)
    thread.start()
    return thread


def register_retrieval(mcp: MCPServer, corpus: Corpus, *, semantic: SemanticLayer | None = None,
                       projects: Projects | None = None) -> None:
    """Register the corpus retrieval tools. None touches the ledger.

    With `projects`, a `client` argument only chooses among the caller's own projects and never
    widens them. Without it, the caller chooses the client, as `hive serve` documents.
    """
    cdir, cldir, rdir, adir = (corpus.concepts_dir, corpus.clients_dir, corpus.records_dir,
                               corpus.assets_dir)
    prebuilt = corpus.prebuilt

    async def allowed(ctx: Context) -> Collection[str] | None:
        return None if projects is None else await projects(ctx)

    async def admit(ctx: Context, client: str | None) -> None:
        held_to = await allowed(ctx)
        # One answer for a project that does not exist and for one the caller may not read.
        if held_to is not None and client and client not in held_to:
            raise ToolError(NO_PROJECT)

    # An open-world claim is a claim that a search can egress. The layer must be on (a key is
    # configured) AND its model must have a declared calibration posture: an un-postured model
    # is never called, so a search sends nothing anywhere.
    calls_out = bool(semantic and semantic.postured)

    @mcp.tool(**read_only("List Concept Cards"))
    @track_tool("list_concepts")
    async def list_concepts(ctx: Context, client: str | None = None,
                            product: str | None = None) -> list[dict]:
        """List selectable OKF cards, lean (id + title, no description). Optionally scope by
        `product`, or by `client` to include that client's memory. For a topic or subject
        question, prefer `find_concepts` - listing the whole catalogue is large. Replaced and
        retired cards are left out."""
        await admit(ctx, client)
        return await run_sync(tools.list_concepts, cdir, cldir, client=client, product=product,
                               prebuilt=prebuilt)

    @mcp.tool(**read_only("Search Concept Cards", open_world=calls_out))
    @track_tool("find_concepts")
    async def find_concepts(
        ctx: Context,
        query: str,
        product: str | None = None,
        limit: int = 20,
        client: str | None = None,
        as_of: str | None = None,
    ) -> list[dict] | dict:
        """Search concept cards by name or by what they mean, and get back a small ranked
        set with descriptions. Use this for any topic or subject question ("explain X",
        "how does Y work") instead of listing the whole catalogue; then load the ids you
        want with `resolve` / `get_card`. Optionally scope by `product`, or by `client` to
        search that client's current memory and issue cards alongside the shared ones.
        Replaced and retired cards, shared or the client's, are not returned. Pass `as_of` as
        YYYY-MM-DD to apply that, and the dates of the client's notes, as of that date.
        Each hit includes the stored `status` and its `since` and `until` dates; a shared card
        has `until` only when its replacement or retirement is still to come.

        Returns a plain list of hits on a keyless deployment. When the optional semantic layer
        is configured it returns `{"hits": [...], "ranking": "jev"|"deterministic_fallback",
        "reason": ...}` instead, so the caller can tell a model ranking from the deterministic
        fallback that is served when the service is unavailable (or the configured model has no
        declared calibration posture); the hits are the same shape either way."""
        await admit(ctx, client)
        return await run_sync(
            tools.find_concepts,
            cdir,
            query,
            clients_dir=cldir,
            product=product,
            limit=limit,
            client=client,
            semantic=semantic,
            as_of=as_of,
            records_dir=rdir,
            prebuilt=prebuilt,
        )

    @mcp.tool(**read_only("Get Card"))
    @track_tool("get_card")
    async def get_card(card_id: str, ctx: Context) -> str:
        """Return the full markdown of one OKF card (concept or client memory) by id. A replaced
        or retired card ends with a line that names the current card to read instead. Strictly
        text-only; when ASSETS_DIR is configured and the card links to available visual assets,
        appends a plain-text notice listing those asset ids for inspection with `get_asset`. When
        RECORDS_DIR (or client records under CLIENTS_DIR) is configured and the card cites
        resolvable source records, appends a bounded plain-text `Available source records` notice
        listing size, table count, top sections and technical anchors for inspection with
        `get_record` or `find_records`."""
        if not may_read(await allowed(ctx), card_id):
            return tools.no_card(card_id)
        return await run_sync(
            tools.get_card_text, cdir, card_id, cldir, assets_dir=adir, records_dir=rdir,
            prebuilt=prebuilt
        )

    @mcp.tool(**read_only("Resolve Card Bundle"))
    @track_tool("resolve")
    async def resolve(
        ctx: Context,
        ids: list[str],
        depth: int = 1,
        client: str | None = None,
        query: str | None = None,
    ) -> dict:
        """Load cards by id plus cross-linked neighbours in the selected client context.
        Links to replaced or retired cards are not followed; one asked for by id comes back with
        a line that names the current card to read instead.
        Optionally pass `query` to rank each card's outgoing links under bundle limits."""
        await admit(ctx, client)
        return await run_sync(
            tools.resolve_cards,
            cdir,
            ids,
            depth=depth,
            max_cards=corpus.max_cards,
            max_chars=corpus.max_chars,
            clients_dir=cldir,
            client=client,
            query=query,
            prebuilt=prebuilt,
        )

    @mcp.tool(**read_only("Search Database Objects"))
    @track_tool("find_db_objects")
    async def find_db_objects(
        query: str,
        kind: str | None = None,
        module: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """Search database objects (tables, packages, procedures, …) by name or by what
        they mean. Use for schema-level questions (specific tables/columns/keys/logic); then
        load the returned ids with `resolve`/`get_card`."""
        return await run_sync(
            dbobjects.search, cdir, query, kind=kind, module=module, limit=limit,
            prebuilt=prebuilt
        )

    @mcp.tool(**read_only("Search Records"))
    @track_tool("find_records")
    async def find_records(
        ctx: Context,
        query: str,
        client: str | None = None,
        kind: str | None = None,
        record: str | None = None,
        card_id: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """Search records: source documents, field mappings, tables and diagrams, kept whole
        beside the cards. Use this for an exact value, a table row, a mapped field or a diagram
        edge. Hits are ranked in the newest version of each record with the scorer of
        `find_db_objects` (a half-remembered name of four or more letters still matches) plus a
        boost for an exact technical identifier of the query. Pass `client` to include that client's records. `kind` keeps one of doc, mapping, table
        or diagram, `record` keeps one record by its id without a version, and `card_id` scopes
        the search to only the source records cited in that card's `sources:` frontmatter
        (enforcing strict client isolation). Load a hit with `get_record`."""
        await admit(ctx, client)
        return await run_sync(
            records.find,
            rdir,
            cldir,
            query,
            client=client,
            kind=kind,
            record=record,
            limit=limit,
            card_id=card_id,
            concepts_dir=cdir,
            prebuilt=prebuilt,
        )

    @mcp.tool(**read_only("Get Record Element"))
    @track_tool("get_record")
    async def get_record(
        ctx: Context,
        record_id: str,
        client: str | None = None,
        offset: int = 0,
        mode: Literal["auto", "outline", "full"] = "auto",
        sections: list[str] | None = None,
        table_format: Literal["markdown", "json"] = "markdown",
    ) -> dict:
        """Return one element, multiple elements, or one version of a record by its id:
        `<namespace>/<doc|mapping|table|diagram>/<name>@<version>[#<element>]`, as `find_records`
        returns it and as a card cites it in `sources`. A client record needs that `client`.

        For whole document records (no `#<element>`):
        - `mode="auto"` (default): returns the full clean body (`text`) plus the `sections`/
          `tables`/`figures` outline (`inline_full: true`) in one call when the body fits within
          16 KB (16,384 bytes); otherwise returns the outline with
          `text_bytes`, `inline_full: false` and a hint to pass `mode="full"` or `sections=[...]`.
        - `mode="full"`: returns paged full document text (`offset`, up to `MAX_CHARS`).
        - `mode="outline"`: returns the outline only.

        Pass `sections=["sec-a", "sec-b", "t1"]` on a whole document record to fetch multiple
        sections and/or tables in requested order within `MAX_CHARS` (reporting any overflow in
        `truncated_sections`).

        For tables (`#t1` or tables in `sections`): `table_format="markdown"` (default) renders
        compact Markdown pipe tables (a leading `row` column holds the row id) or `- [row id] key: value` bullet lines (2 columns);
        `table_format="json"` preserves the raw JSON row array.

        For bulk table records with more than 10,000 rows, `get_record` returns the `record.yaml`
        summary (sheet names, headers, row count, and source files) without loading or inlining
        `rows.jsonl`.

        `newest_versions` says whether a newer version exists. If the answer holds `next_offset`,
        pass it back as `offset` for the rest. `{--text--}` is a deletion and `{++text++}` an
        insertion that the source file still tracks."""
        await admit(ctx, client)
        return await run_sync(
            records.get,
            rdir,
            cldir,
            record_id,
            client=client,
            offset=offset,
            max_chars=corpus.max_chars,
            mode=mode,
            sections=sections,
            table_format=table_format,
        )

    @mcp.tool(**read_only("Get Visual Asset"), structured_output=False)
    @track_tool("get_asset")
    async def get_asset(asset_id: str, ctx: Context,
                        client: str | None = None) -> list[TextContent | ImageContent]:
        """Return one visual asset (PNG, JPEG, WebP or GIF) by asset id as metadata text plus an
        image block. Shared assets (`shared/<path>`) resolve with or without `client`.
        Client-scoped assets (`clients/<client>/<path>`) require that `client`. Requires `ASSETS_DIR` to be configured;
        held-back, oversized or non-image assets are refused."""
        await admit(ctx, client)
        loaded = await run_sync(assets.load_asset, adir, asset_id, client=client)
        return [
            TextContent(type="text", text=loaded.metadata_json()),
            ImageContent(type="image", data=loaded.base64_data, mimeType=loaded.mime_type),
        ]
