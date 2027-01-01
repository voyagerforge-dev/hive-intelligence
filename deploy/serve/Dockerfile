# OKF serving layer: the container image of `hive serve`. Build it from the repository root.
# Mirrors the project-hive connector pattern (python:3.12-slim, non-root, uvicorn on :8000).
# Only the `serve` extra is installed, so the image holds no ingest parser.
# The card corpus is NOT baked in — it is mounted at /data/concepts (a git checkout kept fresh
# by a host-side `git pull` timer), so content updates need no image rebuild.
FROM python:3.12-slim
WORKDIR /app

# docs/pypi.md is the package's readme, which the build reads.
COPY pyproject.toml LICENSE NOTICE /app/
COPY docs/pypi.md /app/docs/pypi.md
COPY src /app/src
RUN pip install --no-cache-dir ".[serve]" \
    && useradd -u 1001 -m svc \
    && mkdir -p /data/scratch \
    && chown -R svc /app /data
USER svc

EXPOSE 8000
# Knowledge connector: LLM-free by default, no secret baked in. NOT read-only as built: the
# default TOOL_PROFILE=full serves ledger and memory tools that write, so set
# TOOL_PROFILE=retrieval at runtime for a connector that must not write. Identity comes from the
# mcp-authmap shim / edge as `x-vf-identity` (same as the other connectors).
#
# LEDGER_DSN is deliberately NOT defaulted here. The ledger is Postgres since 2026-08-19 and
# a default would be a plausible-looking connection string that points nowhere; under the
# default full tool profile `hive serve` refuses to start without one, which is the intended
# behaviour (the retrieval profile above never reads it). OKF_DATA_DIR is no longer
# the ledger, only non-ledger scratch, and is renamed here so a stale mount at /data/ledger
# fails visibly rather than being silently written to.
#
# CLIENTS_DIR is optional, and `hive serve` refuses one that is no directory: mount the clients
# folder at /data/clients, or set CLIENTS_DIR empty to run without client memory.
ENV TRANSPORT=http \
    HOST=0.0.0.0 \
    PORT=8000 \
    CONCEPTS_DIR=/data/concepts \
    CLIENTS_DIR=/data/clients \
    OKF_DATA_DIR=/data/scratch \
    IDENTITY_HEADER=x-vf-identity \
    OKF_DEFAULT_OWNER=local-operator
# OpenAPI: /openapi.json · /docs   ·   MCP: /mcp   ·   health: /healthz
CMD ["hive", "serve", "--http"]
