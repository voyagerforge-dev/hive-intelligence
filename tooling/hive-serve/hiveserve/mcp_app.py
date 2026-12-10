"""MCP door: read + ledger tools over one resolver+ledger core."""
from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import unquote

from hivegen.corpus import require_dir
from hivegen.records import require_shared_records
from mcp.server.fastmcp import Context, FastMCP
from mcp.server.fastmcp.resources.base import Resource
from mcp.server.fastmcp.resources.templates import ResourceTemplate
from mcp.server.fastmcp.resources.types import FunctionResource
from mcp.types import ImageContent, TextContent, ToolAnnotations
from pydantic import Field

from hiveserve import assets, dbobjects, ledger, records, tools
from hiveserve.identity import resolve_owner
from hiveserve.metrics import track_tool
from hiveserve.semantic import SemanticLayer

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
            "annotations": ToolAnnotations(title=title, readOnlyHint=read_only,
                                           destructiveHint=destructive,
                                           idempotentHint=idempotent,
                                           openWorldHint=open_world)}


def owner_from_ctx(ctx: Context, settings) -> str:
    req = getattr(ctx.request_context, "request", None)
    headers = getattr(req, "headers", None)
    return resolve_owner(headers, settings)


class _AssetResourceTemplate(ResourceTemplate):
    """Read-only MCP resource template for shared visual assets (`hive://assets/{+asset_id}`).

    FastMCP's default template matches single path segments with one static MIME type. This
    subclass matches multi-segment shared asset ids and sets each response's verified raster
    MIME type while enforcing the same held-back, path-containment and size checks as
    `get_asset` and refusing all client-scoped assets.
    """

    assets_dir: Path | None = Field(default=None, exclude=True)

    def matches(self, uri: str) -> dict[str, Any] | None:
        if not uri.startswith(assets.ASSET_URI_PREFIX):
            return None
        rest = uri[len(assets.ASSET_URI_PREFIX):]
        if not rest or "?" in rest or "#" in rest:
            return None
        return {"asset_id": unquote(rest)}

    async def create_resource(
        self,
        uri: str,
        params: dict[str, Any],
        context: Any = None,
    ) -> Resource:
        loaded = assets.load_shared_asset(self.assets_dir, str(params["asset_id"]))
        payload = loaded.data

        def _read() -> bytes:
            return payload

        return FunctionResource(
            uri=uri,  # type: ignore[arg-type]
            name=self.name,
            title=self.title,
            description=self.description,
            mime_type=loaded.mime_type,
            icons=self.icons,
            annotations=self.annotations,
            meta=self.meta,
            fn=_read,
        )


def build_mcp(settings, conn_factory, semantic=None) -> FastMCP:
    """The MCP server for the configured TOOL_PROFILE.

    `conn_factory` opens a ledger connection. Only the full profile's tools use it, so under
    `retrieval` it is never called and may be None.
    """
    profile = tool_profile(settings)
    mcp = FastMCP("okf", stateless_http=True, host=settings.host, port=settings.port)
    # Refuse here rather than on the first tool call, the same reason LEDGER_DSN does.
    # An unset CONCEPTS_DIR is Path("."), which exists, so the catalogue used to be built
    # out of whatever markdown sat in the working directory and served as concept cards.
    cdir = require_dir(settings.concepts_dir, setting="CONCEPTS_DIR",
                       what="the concept cards this server serves")
    cldir = settings.clients_dir
    # Shared records are optional: empty is off, and a value that leads to no record is refused
    # rather than served as a corpus with no records.
    rdir = settings.records_dir
    try:
        require_shared_records(rdir)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    # Visual assets are optional: empty is off, and a non-directory path refuses at startup.
    try:
        adir = assets.require_assets_dir(settings.assets_dir)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    # The semantic layer is built once so its cache and circuit breaker persist across tool
    # calls, and is None whenever no TypeSafe key is configured (find_concepts then behaves
    # byte-for-byte as it does today - keyless, LLM-free, portable; the whole on/off gate). A
    # caller may pass a shared layer so the REST and MCP doors use one cache/breaker; left None
    # this door builds its own from settings.
    if semantic is None:
        semantic = SemanticLayer.from_settings(settings)
    _register_retrieval(mcp, settings, cdir, cldir, rdir, adir, semantic)
    if profile == FULL:
        _register_ledger(mcp, settings, conn_factory)
    return mcp


def _register_retrieval(mcp: FastMCP, settings, cdir, cldir, rdir, adir, semantic) -> None:
    """The corpus retrieval tools, registered in every profile. None touches the ledger."""
    # An open-world claim is a claim that a search can egress. The layer must be on (a key is
    # configured) AND its model must have a declared calibration posture: an un-postured model
    # is never called, so a search sends nothing anywhere.
    calls_out = bool(semantic and semantic.postured)

    @mcp.tool(**_read_only("List Concept Cards"))
    @track_tool("list_concepts")
    def list_concepts(client: str | None = None, product: str | None = None) -> list[dict]:
        """List selectable OKF cards, lean (id + title, no description). Optionally scope by
        `product`, or by `client` to include that client's memory. For a topic or subject
        question, prefer `find_concepts` - listing the whole catalogue is large."""
        return tools.list_concepts(cdir, cldir, client=client, product=product)

    @mcp.tool(**_read_only("Search Concept Cards", open_world=calls_out))
    @track_tool("find_concepts")
    def find_concepts(query: str, product: str | None = None, limit: int = 20,
                      client: str | None = None, as_of: str | None = None) -> list[dict] | dict:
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
        return tools.find_concepts(cdir, query, clients_dir=cldir, product=product,
                                   limit=limit, client=client, semantic=semantic, as_of=as_of)

    @mcp.tool(**_read_only("Get Card"))
    @track_tool("get_card")
    def get_card(card_id: str) -> str:
        """Return the full markdown of one OKF card (concept or client memory) by id. Strictly
        text-only; when ASSETS_DIR is configured and the card links to available visual assets,
        appends a plain-text notice listing those asset ids for inspection with `get_asset`."""
        return tools.get_card_text(cdir, card_id, cldir, assets_dir=adir)

    @mcp.tool(**_read_only("Resolve Card Bundle"))
    @track_tool("resolve")
    def resolve(ids: list[str], depth: int = 1, client: str | None = None,
                query: str | None = None) -> dict:
        """Load cards by id plus cross-linked neighbours in the selected client context.
        Optionally pass `query` to rank each card's outgoing links under bundle limits."""
        return tools.resolve_cards(cdir, ids, depth=depth, max_cards=settings.max_cards,
                                   max_chars=settings.max_chars, clients_dir=cldir,
                                   client=client, query=query)

    @mcp.tool(**_read_only("Search Database Objects"))
    @track_tool("find_db_objects")
    def find_db_objects(query: str, kind: str | None = None, module: str | None = None,
                        limit: int = 20) -> list[dict]:
        """Search database objects (tables, packages, procedures, …) by name or by what
        they mean. Use for schema-level questions (specific tables/columns/keys/logic); then
        load the returned ids with `resolve`/`get_card`."""
        return dbobjects.search(cdir, query, kind=kind, module=module, limit=limit)

    @mcp.tool(**_read_only("Search Records"))
    @track_tool("find_records")
    def find_records(query: str, client: str | None = None, kind: str | None = None,
                     record: str | None = None, limit: int = 20) -> list[dict]:
        """Search records: source documents, field mappings, tables and diagrams, kept whole
        beside the cards. Use this for an exact value, a table row, a mapped field or a diagram
        edge. Hits are keyword matches in the newest version of each record. Pass `client` to
        include that client's records. `kind` keeps one of doc, mapping, table or diagram, and
        `record` one record, by its id without a version. Load a hit with `get_record`."""
        return records.find(rdir, cldir, query, client=client, kind=kind, record=record,
                            limit=limit)

    @mcp.tool(**_read_only("Get Record Element"))
    @track_tool("get_record")
    def get_record(record_id: str, client: str | None = None, offset: int = 0) -> dict:
        """Return one section, table, table row, mapping row, figure, tracked change or diagram
        element of a record, or the outline of a whole record, by its id:
        `<namespace>/<doc|mapping|table|diagram>/<name>@<version>#<element>`, as `find_records`
        returns it and as a card cites it in `sources`. A client record needs that `client`.
        `newest_versions` says whether a newer version exists. If the answer holds
        `next_offset`, pass it back as `offset` for the rest. `{--text--}` is a deletion and
        `{++text++}` an insertion that the source file still tracks."""
        return records.get(rdir, cldir, record_id, client=client, offset=offset,
                           max_chars=settings.max_chars)

    @mcp.tool(**_read_only("Get Visual Asset"), structured_output=False)
    @track_tool("get_asset")
    def get_asset(asset_id: str, client: str | None = None) -> list[TextContent | ImageContent]:
        """Return one visual asset (PNG, JPEG, WebP or GIF) by asset id as metadata text plus an
        image block. Shared assets resolve with or without `client`. Client-scoped assets
        (`clients/<client>/...`) require that `client`. Requires `ASSETS_DIR` to be configured;
        held-back, oversized or non-image assets are refused."""
        loaded = assets.load_asset(adir, asset_id, client=client)
        return [
            TextContent(type="text", text=loaded.metadata_json()),
            ImageContent(type="image", data=loaded.base64_data, mimeType=loaded.mime_type),
        ]

    # Read-only MCP Resource URI template for shared (non-client) visual assets only.
    # Client-scoped paths are explicitly refused by `assets.load_shared_asset`.
    def _shared_asset_placeholder(asset_id: str) -> bytes:
        return assets.load_shared_asset(adir, asset_id).data

    asset_template = _AssetResourceTemplate(
        uri_template="hive://assets/{+asset_id}",
        name="shared_asset",
        title="Shared Visual Asset",
        description=(
            "Read a shared visual asset (PNG, JPEG, WebP or GIF) from ASSETS_DIR. "
            "Held-back and client-scoped assets are refused."
        ),
        mime_type="image/*",
        fn=_shared_asset_placeholder,
        parameters={
            "type": "object",
            "properties": {"asset_id": {"type": "string"}},
            "required": ["asset_id"],
        },
        context_kwarg=None,
        assets_dir=adir,
    )
    mcp._resource_manager._templates[asset_template.uri_template] = asset_template

    dbobjects.warm(cdir)   # parse the manifests now, off the request path, rather than on a user's first search


def _register_ledger(mcp: FastMCP, settings, conn_factory) -> None:
    """The work-ledger and personal-memory tools, registered only in the full profile.

    Every one is owner-scoped: the owner comes from the trusted identity header, never from a
    tool argument. Seven of the ten write.
    """

    @mcp.tool(**_writes("Start Objective", destructive=False, idempotent=False))
    @track_tool("start_objective")
    def start_objective(mode: str, goal: str, ctx: Context,
                        external_ref: dict | None = None) -> dict:
        """Start a tracked objective (mode: investigate|implement|learn)."""
        with conn_factory() as conn:
            return ledger.start_objective(conn, owner=owner_from_ctx(ctx, settings),
                                          mode=mode, goal=goal, external_ref=external_ref)

    @mcp.tool(**_read_only("List Objectives"))
    @track_tool("list_objectives")
    def list_objectives(ctx: Context, status: str | None = None) -> list[dict]:
        """List the caller's objectives, optionally filtered by status."""
        with conn_factory() as conn:
            return ledger.list_objectives(conn, owner=owner_from_ctx(ctx, settings), status=status)

    @mcp.tool(**_read_only("Get Objective"))
    @track_tool("get_objective")
    def get_objective(objective_id: str, ctx: Context) -> dict | None:
        """Rehydrate one objective with its full entry log."""
        with conn_factory() as conn:
            return ledger.get_objective(conn, owner=owner_from_ctx(ctx, settings),
                                        objective_id=objective_id)

    @mcp.tool(**_writes("Append Objective Entry", destructive=False, idempotent=False))
    @track_tool("append_entry")
    def append_entry(objective_id: str, kind: str, content: str, ctx: Context,
                     card_ids: list[str] | None = None) -> dict | None:
        """Append an entry (plan|step|finding|decision|quiz_result|note) to an objective."""
        with conn_factory() as conn:
            return ledger.append_entry(conn, owner=owner_from_ctx(ctx, settings),
                                       objective_id=objective_id, kind=kind,
                                       content=content, card_ids=card_ids)

    @mcp.tool(**_writes("Set Objective Status", destructive=True, idempotent=True))
    @track_tool("set_status")
    def set_status(objective_id: str, status: str, ctx: Context) -> dict | None:
        """Set an objective's status (open|active|resolved|done). Replaces the current status;
        the previous one is not kept."""
        with conn_factory() as conn:
            return ledger.set_status(conn, owner=owner_from_ctx(ctx, settings),
                                     objective_id=objective_id, status=status)

    @mcp.tool(**_writes("Record Quiz Result", destructive=False, idempotent=False))
    @track_tool("record_quiz_result")
    def record_quiz_result(objective_id: str, concept_id: str, score: float, ctx: Context,
                           detail: str | None = None) -> dict | None:
        """Record a learning quiz result against an objective."""
        with conn_factory() as conn:
            return ledger.record_quiz_result(conn, owner=owner_from_ctx(ctx, settings),
                                             objective_id=objective_id, concept_id=concept_id,
                                             score=score, detail=detail)

    @mcp.tool(**_writes("Save Personal Memory", destructive=False, idempotent=False))
    @track_tool("remember")
    def remember(text: str, ctx: Context, tags: list[str] | None = None,
                 card_ids: list[str] | None = None, external_ref: dict | None = None,
                 client: str | None = None) -> dict:
        """Save a private personal memory (owner-scoped; optional client tag)."""
        with conn_factory() as conn:
            return ledger.remember(conn, owner=owner_from_ctx(ctx, settings), text=text, tags=tags,
                                   card_ids=card_ids, external_ref=external_ref, client=client)

    @mcp.tool(**_read_only("Recall Personal Memories"))
    @track_tool("recall")
    def recall(ctx: Context, query: str | None = None, tags: list[str] | None = None,
               card_id: str | None = None, client: str | None = None,
               limit: int = 20) -> list[dict]:
        """Recall your personal memories by substring/tag/card/client filter."""
        with conn_factory() as conn:
            return ledger.recall(conn, owner=owner_from_ctx(ctx, settings), query=query,
                                 tags=tags, card_id=card_id, client=client, limit=limit)

    @mcp.tool(**_writes("Delete Personal Memory", destructive=True, idempotent=True))
    @track_tool("forget")
    def forget(memory_id: str, ctx: Context) -> dict:
        """Delete one of your personal memories."""
        with conn_factory() as conn:
            return {"deleted": ledger.forget(conn, owner=owner_from_ctx(ctx, settings),
                                             memory_id=memory_id)}

    @mcp.tool(**_writes("Request Memory Promotion", destructive=True, idempotent=True))
    @track_tool("promote")
    def promote(memory_id: str, ctx: Context) -> dict:
        """Prepare a personal memory for client-scoped promotion (requires a client). Marks the
        memory promotion_requested, which no tool here undoes; writes nothing to the corpus."""
        with conn_factory() as conn:
            return ledger.promote_memory(conn, owner=owner_from_ctx(ctx, settings),
                                         memory_id=memory_id)
