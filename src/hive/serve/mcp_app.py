"""MCP door: read + ledger tools over one resolver+ledger core."""
from __future__ import annotations

import functools
import logging
import threading
from collections.abc import Callable
from typing import Any, Literal

import anyio
from mcp.extensions.skills.server import Skills
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import ImageContent, TextContent

from hive.core.corpus import require_dir
from hive.core.mcp import refusals, tool_annotations
from hive.corpus.manifest import require_supported_schema
from hive.gen.records import require_shared_records
from hive.serve import assets, dbobjects, ledger, records, resolver, search_index, skills, tools
from hive.serve.identity import resolve_owner
from hive.serve.metrics import track_tool
from hive.serve.semantic import SemanticLayer

logger = logging.getLogger(__name__)

# TOOL_PROFILE values. `full` registers every tool: retrieval, the per-owner work ledger and
# personal memory. It is the default because it is what every deployment ran before the
# setting existed. `retrieval` registers the eight corpus retrieval tools and nothing that
# touches the ledger. The exclusion is made here, on the server: an excluded tool is absent
# from tools/list, and a call naming it is refused as unknown whatever the client does.
FULL = "full"
RETRIEVAL = "retrieval"


def tool_profile(settings) -> str:
    """The configured tool profile, or a refusal naming TOOL_PROFILE.

    Empty is refused, not read as the default. Unset already means `full`, and a value that
    templated out to nothing must not quietly become the profile that writes. The two values
    are matched exactly: 'RETRIEVAL' or ' full ' is a spelling error, not a profile.
    """
    profile = settings.tool_profile
    if profile not in (FULL, RETRIEVAL):
        raise SystemExit(
            f"TOOL_PROFILE is {settings.tool_profile!r}. Set it to 'full' (every tool, "
            f"including the ledger and memory tools that write) or 'retrieval' (the eight "
            f"read-only retrieval tools and no ledger), or leave it unset for 'full'.")
    return profile


# What each tool tells a client about itself. Annotations are hints: they decide how a client
# labels a tool and when it asks before calling one, and the MCP specification tells clients
# never to trust them from an untrusted server. Nothing here enforces them - the profile above
# is the control - but every one must still be true, in the specification's own terms:
#
#   read-only    changes nothing. Opening a ledger connection runs CREATE TABLE IF NOT EXISTS,
#                which bootstraps an empty schema once and changes no row.
#   destructive  anything that is not purely additive. set_status and promote overwrite a
#                value in place and keep no record of the old one; forget deletes a row.
#   idempotent   repeating the call changes nothing further, apart from the updated_at stamp
#                the server keeps for itself.
#   open world   the tool may reach something outside this server's corpus and ledger.
#
# `title` is what current clients display; `annotations.title` is where clients of the
# 2025-03-26 protocol, which had no top-level title, look. Both are set, always the same.


def _read_only(title: str, *, open_world: bool = False) -> dict[str, Any]:
    return _labels(title, read_only=True, destructive=False, idempotent=True,
                   open_world=open_world)


def _writes(title: str, *, destructive: bool, idempotent: bool) -> dict[str, Any]:
    return _labels(title, read_only=False, destructive=destructive, idempotent=idempotent,
                   open_world=False)


def _labels(title: str, *, read_only: bool, destructive: bool, idempotent: bool,
            open_world: bool) -> dict[str, Any]:
    return {"title": title,
            "annotations": tool_annotations(title, read_only=read_only, destructive=destructive,
                                            idempotent=idempotent, open_world=open_world)}


async def _run_sync[**P, R](fn: Callable[P, R], /, *args: P.args, **kwargs: P.kwargs) -> R:
    """Run a synchronous tool body on AnyIO's worker thread pool so it cannot block the loop.

    A ValueError from the body is a refusal of the caller's input (a bad date, an oversized
    asset).
    """
    with refusals(ValueError):
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))


def owner_from_ctx(ctx: Context, settings) -> str:
    req = getattr(ctx.request_context, "request", None)
    headers = getattr(req, "headers", None)
    return resolve_owner(headers, settings)


def build_mcp(settings, conn_factory, semantic=None, prebuilt=None) -> MCPServer:
    """The MCP server for the configured TOOL_PROFILE.

    `conn_factory` opens a ledger connection. Only the full profile's tools use it, so under
    `retrieval` it is never called and may be None.
    """
    profile = tool_profile(settings)
    mcp = MCPServer("okf", extensions=skills_extensions(settings))
    # Refuse here rather than on the first tool call, the same reason LEDGER_DSN does.
    # An unset CONCEPTS_DIR is Path("."), which exists, so the catalogue used to be built
    # out of whatever markdown sat in the working directory and served as concept cards.
    cdir = require_dir(settings.concepts_dir, setting="CONCEPTS_DIR",
                       what="the concept cards this server serves")
    require_supported_schema(settings.corpus_dir, cdir)
    # Client memory is optional: empty is off, and a path that is no folder is refused, because
    # every search would otherwise miss the client's cards and say nothing.
    cldir = settings.clients_dir.strip()
    if cldir:
        require_dir(cldir, setting="CLIENTS_DIR",
                    what="client memory and client records (leave CLIENTS_DIR empty to do "
                         "without them)")
    # Shared records are optional: empty is off, and a value that leads to no record is refused
    # rather than served as a corpus with no records.
    rdir = settings.records_dir
    try:
        require_shared_records(rdir)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    # Visual assets are optional: empty is off, and a path that is not a directory or that
    # overlaps the corpus refuses at startup.
    try:
        adir = assets.require_assets_dir(
            settings.assets_dir,
            corpus_dirs={"CONCEPTS_DIR": cdir, "CLIENTS_DIR": cldir, "RECORDS_DIR": rdir})
    except ValueError as error:
        raise SystemExit(str(error)) from None
    # The semantic layer is built once so its cache and circuit breaker persist across tool
    # calls, and is None whenever no TypeSafe key is configured (find_concepts then behaves
    # byte-for-byte as it does today - keyless, LLM-free, portable; the whole on/off gate). A
    # caller may pass a shared layer so the REST and MCP doors use one cache/breaker; left None
    # this door builds its own from settings.
    if semantic is None:
        semantic = SemanticLayer.from_settings(settings)
    # The search index is optional too, and shared with the REST door in the same way.
    if prebuilt is None:
        prebuilt = search_index.require_index(settings.index_path)
    _register_retrieval(mcp, settings, cdir, cldir, rdir, adir, semantic, prebuilt)
    if profile == FULL:
        _register_ledger(mcp, settings, conn_factory)
    return mcp


def skills_extensions(settings) -> list[Skills]:
    """The Skills extension over SKILLS_DIR, or none when the setting is empty.

    Empty is off, never the working directory: Path("") is Path("."), which exists, and would
    publish whatever folders sat beside the process as skills.
    """
    if not settings.skills_dir.strip():
        return []
    sdir = require_dir(settings.skills_dir, setting="SKILLS_DIR",
                       what="the skills this server serves")
    try:
        return [Skills(skills.load_skills(sdir))]
    except skills.SkillError as error:
        raise SystemExit(f"SKILLS_DIR={settings.skills_dir}: {error}") from None


def _warm_indexes(concepts_dir, clients_dir, records_dir,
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


def _register_retrieval(mcp: MCPServer, settings, cdir, cldir, rdir, adir, semantic,
                        prebuilt: search_index.SearchIndex | None) -> None:
    """The corpus retrieval tools, registered in every profile. None touches the ledger."""
    # An open-world claim is a claim that a search can egress. The layer must be on (a key is
    # configured) AND its model must have a declared calibration posture: an un-postured model
    # is never called, so a search sends nothing anywhere.
    calls_out = bool(semantic and semantic.postured)

    @mcp.tool(**_read_only("List Concept Cards"))
    @track_tool("list_concepts")
    async def list_concepts(client: str | None = None, product: str | None = None) -> list[dict]:
        """List selectable OKF cards, lean (id + title, no description). Optionally scope by
        `product`, or by `client` to include that client's memory. For a topic or subject
        question, prefer `find_concepts` - listing the whole catalogue is large."""
        return await _run_sync(tools.list_concepts, cdir, cldir, client=client, product=product,
                               prebuilt=prebuilt)

    @mcp.tool(**_read_only("Search Concept Cards", open_world=calls_out))
    @track_tool("find_concepts")
    async def find_concepts(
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
        Pass `as_of` as YYYY-MM-DD to search that client's notes current on that date.
        Each hit includes the stored `status` and the note's `since` and `until` dates.

        Returns a plain list of hits on a keyless deployment. When the optional semantic layer
        is configured it returns `{"hits": [...], "ranking": "jev"|"deterministic_fallback",
        "reason": ...}` instead, so the caller can tell a model ranking from the deterministic
        fallback that is served when the service is unavailable (or the configured model has no
        declared calibration posture); the hits are the same shape either way."""
        return await _run_sync(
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

    @mcp.tool(**_read_only("Get Card"))
    @track_tool("get_card")
    async def get_card(card_id: str) -> str:
        """Return the full markdown of one OKF card (concept or client memory) by id. Strictly
        text-only; when ASSETS_DIR is configured and the card links to available visual assets,
        appends a plain-text notice listing those asset ids for inspection with `get_asset`. When
        RECORDS_DIR (or client records under CLIENTS_DIR) is configured and the card cites
        resolvable source records, appends a bounded plain-text `Available source records` notice
        listing size, table count, top sections and technical anchors for inspection with
        `get_record` or `find_records`."""
        return await _run_sync(
            tools.get_card_text, cdir, card_id, cldir, assets_dir=adir, records_dir=rdir
        )

    @mcp.tool(**_read_only("Resolve Card Bundle"))
    @track_tool("resolve")
    async def resolve(
        ids: list[str],
        depth: int = 1,
        client: str | None = None,
        query: str | None = None,
    ) -> dict:
        """Load cards by id plus cross-linked neighbours in the selected client context.
        Optionally pass `query` to rank each card's outgoing links under bundle limits."""
        return await _run_sync(
            tools.resolve_cards,
            cdir,
            ids,
            depth=depth,
            max_cards=settings.max_cards,
            max_chars=settings.max_chars,
            clients_dir=cldir,
            client=client,
            query=query,
            prebuilt=prebuilt,
        )

    @mcp.tool(**_read_only("Search Database Objects"))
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
        return await _run_sync(
            dbobjects.search, cdir, query, kind=kind, module=module, limit=limit,
            prebuilt=prebuilt
        )

    @mcp.tool(**_read_only("Search Records"))
    @track_tool("find_records")
    async def find_records(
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
        return await _run_sync(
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

    @mcp.tool(**_read_only("Get Record Element"))
    @track_tool("get_record")
    async def get_record(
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
        return await _run_sync(
            records.get,
            rdir,
            cldir,
            record_id,
            client=client,
            offset=offset,
            max_chars=settings.max_chars,
            mode=mode,
            sections=sections,
            table_format=table_format,
        )

    @mcp.tool(**_read_only("Get Visual Asset"), structured_output=False)
    @track_tool("get_asset")
    async def get_asset(asset_id: str, client: str | None = None) -> list[TextContent | ImageContent]:
        """Return one visual asset (PNG, JPEG, WebP or GIF) by asset id as metadata text plus an
        image block. Shared assets (`shared/<path>`) resolve with or without `client`.
        Client-scoped assets (`clients/<client>/<path>`) require that `client`. Requires `ASSETS_DIR` to be configured;
        held-back, oversized or non-image assets are refused."""
        loaded = await _run_sync(assets.load_asset, adir, asset_id, client=client)
        return [
            TextContent(type="text", text=loaded.metadata_json()),
            ImageContent(type="image", data=loaded.base64_data, mimeType=loaded.mime_type),
        ]

    if prebuilt is None:
        dbobjects.warm(cdir)   # parse the manifests now, off the request path, rather than on a user's first search
    _warm_indexes(cdir, cldir, rdir, prebuilt)


def _register_ledger(mcp: MCPServer, settings, conn_factory) -> None:
    """The work-ledger and personal-memory tools, registered only in the full profile.

    Every one is owner-scoped: the owner comes from the trusted identity header, never from a
    tool argument. Seven of the ten write.
    """

    def _in_ledger[R](fn: Callable[..., R], /, *args: Any, **kwargs: Any) -> R:
        with conn_factory() as conn:
            return fn(conn, *args, **kwargs)

    @mcp.tool(**_writes("Start Objective", destructive=False, idempotent=False))
    @track_tool("start_objective")
    async def start_objective(
        mode: str,
        goal: str,
        ctx: Context,
        external_ref: dict | None = None,
    ) -> dict:
        """Start a tracked objective (mode: investigate|implement|learn)."""
        owner = owner_from_ctx(ctx, settings)
        return await _run_sync(
            _in_ledger,
            ledger.start_objective,
            owner=owner,
            mode=mode,
            goal=goal,
            external_ref=external_ref,
        )

    @mcp.tool(**_read_only("List Objectives"))
    @track_tool("list_objectives")
    async def list_objectives(ctx: Context, status: str | None = None) -> list[dict]:
        """List the caller's objectives, optionally filtered by status."""
        owner = owner_from_ctx(ctx, settings)
        return await _run_sync(_in_ledger, ledger.list_objectives, owner=owner, status=status)

    @mcp.tool(**_read_only("Get Objective"))
    @track_tool("get_objective")
    async def get_objective(objective_id: str, ctx: Context) -> dict | None:
        """Rehydrate one objective with its full entry log."""
        owner = owner_from_ctx(ctx, settings)
        return await _run_sync(
            _in_ledger, ledger.get_objective, owner=owner, objective_id=objective_id
        )

    @mcp.tool(**_writes("Append Objective Entry", destructive=False, idempotent=False))
    @track_tool("append_entry")
    async def append_entry(
        objective_id: str,
        kind: str,
        content: str,
        ctx: Context,
        card_ids: list[str] | None = None,
    ) -> dict | None:
        """Append an entry (plan|step|finding|decision|quiz_result|note) to an objective."""
        owner = owner_from_ctx(ctx, settings)
        return await _run_sync(
            _in_ledger,
            ledger.append_entry,
            owner=owner,
            objective_id=objective_id,
            kind=kind,
            content=content,
            card_ids=card_ids,
        )

    @mcp.tool(**_writes("Set Objective Status", destructive=True, idempotent=True))
    @track_tool("set_status")
    async def set_status(objective_id: str, status: str, ctx: Context) -> dict | None:
        """Set an objective's status (open|active|resolved|done). Replaces the current status;
        the previous one is not kept."""
        owner = owner_from_ctx(ctx, settings)
        return await _run_sync(
            _in_ledger,
            ledger.set_status,
            owner=owner,
            objective_id=objective_id,
            status=status,
        )

    @mcp.tool(**_writes("Record Quiz Result", destructive=False, idempotent=False))
    @track_tool("record_quiz_result")
    async def record_quiz_result(
        objective_id: str,
        concept_id: str,
        score: float,
        ctx: Context,
        detail: str | None = None,
    ) -> dict | None:
        """Record a learning quiz result against an objective."""
        owner = owner_from_ctx(ctx, settings)
        return await _run_sync(
            _in_ledger,
            ledger.record_quiz_result,
            owner=owner,
            objective_id=objective_id,
            concept_id=concept_id,
            score=score,
            detail=detail,
        )

    @mcp.tool(**_writes("Save Personal Memory", destructive=False, idempotent=False))
    @track_tool("remember")
    async def remember(
        text: str,
        ctx: Context,
        tags: list[str] | None = None,
        card_ids: list[str] | None = None,
        external_ref: dict | None = None,
        client: str | None = None,
    ) -> dict:
        """Save a private personal memory (owner-scoped; optional client tag)."""
        owner = owner_from_ctx(ctx, settings)
        return await _run_sync(
            _in_ledger,
            ledger.remember,
            owner=owner,
            text=text,
            tags=tags,
            card_ids=card_ids,
            external_ref=external_ref,
            client=client,
        )

    @mcp.tool(**_read_only("Recall Personal Memories"))
    @track_tool("recall")
    async def recall(
        ctx: Context,
        query: str | None = None,
        tags: list[str] | None = None,
        card_id: str | None = None,
        client: str | None = None,
        limit: int = 20,
    ) -> list[dict]:
        """Recall your personal memories by substring/tag/card/client filter."""
        owner = owner_from_ctx(ctx, settings)
        return await _run_sync(
            _in_ledger,
            ledger.recall,
            owner=owner,
            query=query,
            tags=tags,
            card_id=card_id,
            client=client,
            limit=limit,
        )

    @mcp.tool(**_writes("Delete Personal Memory", destructive=True, idempotent=True))
    @track_tool("forget")
    async def forget(memory_id: str, ctx: Context) -> dict:
        """Delete one of your personal memories."""
        owner = owner_from_ctx(ctx, settings)
        deleted = await _run_sync(_in_ledger, ledger.forget, owner=owner, memory_id=memory_id)
        return {"deleted": deleted}

    @mcp.tool(**_writes("Request Memory Promotion", destructive=True, idempotent=True))
    @track_tool("promote")
    async def promote(memory_id: str, ctx: Context) -> dict:
        """Prepare a personal memory for client-scoped promotion (requires a client). Marks the
        memory promotion_requested, which no tool here undoes; writes nothing to the corpus."""
        owner = owner_from_ctx(ctx, settings)
        return await _run_sync(
            _in_ledger, ledger.promote_memory, owner=owner, memory_id=memory_id
        )
