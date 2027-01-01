"""Entrypoint: `hive serve` (MCP/REST) and `hive eval-deep` (multi-turn raw-source eval)."""
from __future__ import annotations

import argparse
from contextlib import asynccontextmanager

from mcp.server.transport_security import TransportSecuritySettings

from hive.serve import deep_eval, ledger
from hive.serve.app import build_rest_router
from hive.serve.config import get_settings
from hive.serve.mcp_app import FULL, RETRIEVAL, build_mcp, tool_profile
from hive.serve.metrics import PrometheusHTTPMiddleware, register_content_collector
from hive.serve.search_index import require_index
from hive.serve.semantic import SemanticLayer

# The MCP door checks the Host header against localhost names when bound to loopback, as main did.
# Any other bind sits behind the authenticating proxy, which forwards the public name, so the check is
# off there, as main had it. None lets the SDK apply its loopback default.
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


def mcp_transport_security(host: str) -> TransportSecuritySettings | None:
    if host in LOOPBACK_HOSTS:
        return None
    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


def _choose_transport(http_flag: bool, stdio_flag: bool, settings) -> str:
    if http_flag:
        return "http"
    if stdio_flag:
        return "stdio"
    return settings.transport


def _conn_factory(settings):
    """The ledger connection factory, or None under the retrieval tool profile.

    The retrieval profile registers no tool that touches the ledger and opens no connection
    for anything else, so it needs no LEDGER_DSN and does not read one that is set. A process
    that never builds a factory cannot write the ledger, whatever a caller asks of it. The
    profile is checked first, so a mistyped TOOL_PROFILE is what an operator is told about,
    not the LEDGER_DSN they meant to drop.

    Otherwise fails here rather than at the first tool call. The SQLite version built a path and
    created the file if it was missing, so a deployment pointed at the wrong directory
    came up healthy and served an empty ledger to whoever asked. There is no equivalent
    accident with a DSN: either it is set and reachable, or this refuses to start.

    It refuses with `SystemExit`, which is what `require_dir` raises for `CONCEPTS_DIR`
    and what prints the message without a traceback. An unset setting is a configuration
    mistake whose message already says which setting and why; carrying it out as an
    ordinary exception buried that sentence under fifteen frames of uvicorn and psycopg
    internals, which add nothing a reader can act on and make a one-setting mistake read
    as a crash. `getting-started.md` documents the single line.
    """
    if tool_profile(settings) == RETRIEVAL:
        return None
    if not settings.ledger_dsn:
        raise SystemExit(
            f"LEDGER_DSN is not set, and the active TOOL_PROFILE is '{FULL}', which registers "
            f"the ledger and memory tools that write. TOOL_PROFILE={RETRIEVAL} registers the "
            f"eight read-only retrieval tools and needs no ledger. The ledger is Postgres since "
            f"2026-08-19; there is no file fallback, because falling back is how an empty "
            f"ledger gets served as if it were the real one."
        )
    dsn = settings.ledger_dsn
    return lambda: ledger.session(dsn)


def build_http_app(settings):
    from fastapi import FastAPI

    # One semantic layer shared by both doors, so the REST and MCP consumers see one ranking
    # behind one cache and one circuit breaker rather than two that trip independently. None
    # with no key configured, which both doors read as "keyless".
    semantic = SemanticLayer.from_settings(settings)
    conn_factory = _conn_factory(settings)
    # One search index for both doors, for the same reason.
    prebuilt = require_index(settings.index_path)
    mcp = build_mcp(settings, conn_factory, semantic=semantic, prebuilt=prebuilt)

    @asynccontextmanager
    async def lifespan(app):
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="OKF Serving Layer", lifespan=lifespan)
    app.include_router(build_rest_router(settings, semantic=semantic, prebuilt=prebuilt))
    app.mount("/", mcp.streamable_http_app(stateless_http=True, host=settings.host,
                                          transport_security=mcp_transport_security(settings.host)))
    try:
        register_content_collector(settings.concepts_dir, settings.clients_dir, conn_factory,
                                   prebuilt=prebuilt)
    except ValueError:
        pass  # already registered (e.g. a second build_http_app in the same process/test run)
    return PrometheusHTTPMiddleware(app)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(prog="hive")
    sub = parser.add_subparsers(dest="cmd", required=True)
    serve = sub.add_parser("serve", help="Run the Hive MCP/REST server.")
    grp = serve.add_mutually_exclusive_group()
    grp.add_argument("--stdio", action="store_true")
    grp.add_argument("--http", action="store_true")
    eval_deep = sub.add_parser(
        "eval-deep",
        help="Run multi-turn raw-source evaluation over live hive serve retrieval tools.",
    )
    deep_eval.add_cli_arguments(eval_deep)
    args = parser.parse_args(argv)
    if args.cmd == "eval-deep":
        deep_eval.run_cli(args)
        return
    settings = get_settings()
    transport = _choose_transport(args.http, args.stdio, settings)
    if transport == "http":
        import uvicorn

        uvicorn.run(build_http_app(settings), host=settings.host, port=settings.port)
    else:
        build_mcp(settings, _conn_factory(settings)).run(transport="stdio")


if __name__ == "__main__":
    main()
