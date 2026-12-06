"""MCP door for hive-author: two hard-separated write tools that file GitHub issues into the
existing OKF Actions. No corpus/ledger read; only issues:write via the injected client."""
from __future__ import annotations

from typing import Any

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import ToolAnnotations

from hiveauthor import metrics, submissions
from hiveauthor.identity import resolve_owner

# What each tool tells a client about itself. Annotations are hints: they decide how a client
# labels a tool and when it asks before calling one, and the MCP specification tells clients
# never to trust them from an untrusted server. Nothing here enforces them - nothing in the
# hints stops a call from filing - but every one must still be true, in the specification's own
# terms:
#
#   read-only    changes nothing. Both tools change an external forge.
#   destructive  anything that is not purely additive. Both tools POST one new issue and
#                overwrite or delete nothing, here or on the forge: the forge only ever gains
#                issues it did not have.
#   idempotent   repeating the call changes nothing further. Every accepted call files a
#                brand-new issue with a new number; the forge has no dedup, so repeats arrive
#                as repeats.
#   open world   the tool reaches an external forge that is not this server. A filed issue is
#                visible to anyone who can see the repository, and forge workflows may react to
#                it; the server cannot take it back.
#
# `title` is what current clients display; `annotations.title` is where clients of the
# 2025-03-26 protocol, which had no top-level title, look. Both are set, always the same.


def _files_issue(title: str) -> dict[str, Any]:
    """The truthful label of one issue-filing tool, identical for both."""
    return {"title": title,
            "annotations": ToolAnnotations(title=title, readOnlyHint=False,
                                           destructiveHint=False,
                                           idempotentHint=False,
                                           openWorldHint=True)}


def owner_from_ctx(ctx: Context, settings) -> str:
    req = getattr(ctx.request_context, "request", None)
    headers = getattr(req, "headers", None)
    return resolve_owner(headers, settings)


def build_mcp(settings, gh_factory) -> FastMCP:
    mcp = FastMCP("hive-author", stateless_http=True, host=settings.host, port=settings.port)

    @mcp.tool(**_files_issue("Submit Memory Promotion"))
    def submit_memory_promotion(client: str, product: str, title: str, lesson: str, ctx: Context,
                                context: str = "", platform: str = "",
                                related: list[str] | None = None,
                                citations: list[str] | None = None) -> dict:
        """File a CLIENT-scoped memory-promotion issue (requires a client; never touches core
        knowledge). Opens a hive-memory issue for CODEOWNER approve-label + Action. Every accepted
        call files one new issue; repeating it files another."""
        owner = owner_from_ctx(ctx, settings)
        with metrics.record("submit_memory_promotion") as out:
            try:
                sub = submissions.build_memory_submission(
                    owner=owner, client=client, product=product, title=title, lesson=lesson,
                    context=context, platform=platform, related=related, citations=citations)
            except ValueError as e:
                out[0] = "rejected"
                return {"error": str(e)}
            result = gh_factory().create_issue(**sub)
            out[0] = "filed"
            return result

    @mcp.tool(**_files_issue("Submit Correction"))
    def submit_correction(target_concept_id: str, corrected_fact: str, rationale: str, ctx: Context,
                          citations: list[str] | None = None,
                          supersedes: list[str] | None = None) -> dict:
        """File a CORE-knowledge correction issue against a concept id (never client-scoped).
        Opens a hive-correction issue for CODEOWNER approve-label + Action. Every accepted call
        files one new issue; repeating it files another."""
        owner = owner_from_ctx(ctx, settings)
        with metrics.record("submit_correction") as out:
            try:
                sub = submissions.build_correction_submission(
                    owner=owner, target_concept_id=target_concept_id,
                    corrected_fact=corrected_fact, rationale=rationale,
                    citations=citations, supersedes=supersedes)
            except ValueError as e:
                out[0] = "rejected"
                return {"error": str(e)}
            result = gh_factory().create_issue(**sub)
            out[0] = "filed"
            return result

    return mcp
