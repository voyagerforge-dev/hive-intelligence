"""MCP door: read + ledger tools over one resolver+ledger core."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from mcp.extensions.skills.server import Skills
from mcp.server.mcpserver import Context, MCPServer

from hive.core.corpus import require_dir
from hive.serve import dbobjects, ledger, skills
from hive.serve.identity import resolve_owner
from hive.serve.metrics import track_tool
from hive.serve.retrieval import labels, open_corpus, read_only, register_retrieval, run_sync
from hive.serve.retrieval import warm_indexes as _warm_indexes
from hive.serve.semantic import SemanticLayer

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


def _writes(title: str, *, destructive: bool, idempotent: bool) -> dict[str, Any]:
    return labels(title, read_only=False, destructive=destructive, idempotent=idempotent,
                  open_world=False)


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
    corpus = open_corpus(settings, prebuilt=prebuilt)
    # The semantic layer is built once so its cache and circuit breaker persist across tool
    # calls, and is None whenever no TypeSafe key is configured (find_concepts then behaves
    # byte-for-byte as it does today - keyless, LLM-free, portable; the whole on/off gate). A
    # caller may pass a shared layer so the REST and MCP doors use one cache/breaker; left None
    # this door builds its own from settings.
    if semantic is None:
        semantic = SemanticLayer.from_settings(settings)
    register_retrieval(mcp, corpus, semantic=semantic)
    if corpus.prebuilt is None:
        dbobjects.warm(corpus.concepts_dir)   # parse the manifests now, off the request path, rather than on a user's first search
    _warm_indexes(corpus.concepts_dir, corpus.clients_dir, corpus.records_dir, corpus.prebuilt)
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
        return await run_sync(
            _in_ledger,
            ledger.start_objective,
            owner=owner,
            mode=mode,
            goal=goal,
            external_ref=external_ref,
        )

    @mcp.tool(**read_only("List Objectives"))
    @track_tool("list_objectives")
    async def list_objectives(ctx: Context, status: str | None = None) -> list[dict]:
        """List the caller's objectives, optionally filtered by status."""
        owner = owner_from_ctx(ctx, settings)
        return await run_sync(_in_ledger, ledger.list_objectives, owner=owner, status=status)

    @mcp.tool(**read_only("Get Objective"))
    @track_tool("get_objective")
    async def get_objective(objective_id: str, ctx: Context) -> dict | None:
        """Rehydrate one objective with its full entry log."""
        owner = owner_from_ctx(ctx, settings)
        return await run_sync(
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
        return await run_sync(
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
        return await run_sync(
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
        return await run_sync(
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
        return await run_sync(
            _in_ledger,
            ledger.remember,
            owner=owner,
            text=text,
            tags=tags,
            card_ids=card_ids,
            external_ref=external_ref,
            client=client,
        )

    @mcp.tool(**read_only("Recall Personal Memories"))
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
        return await run_sync(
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
        deleted = await run_sync(_in_ledger, ledger.forget, owner=owner, memory_id=memory_id)
        return {"deleted": deleted}

    @mcp.tool(**_writes("Request Memory Promotion", destructive=True, idempotent=True))
    @track_tool("promote")
    async def promote(memory_id: str, ctx: Context) -> dict:
        """Prepare a personal memory for client-scoped promotion (requires a client). Marks the
        memory promotion_requested, which no tool here undoes; writes nothing to the corpus."""
        owner = owner_from_ctx(ctx, settings)
        return await run_sync(
            _in_ledger, ledger.promote_memory, owner=owner, memory_id=memory_id
        )
