#!/usr/bin/env bash
# Detached pipeline run — does NOT babysit. Logs to the repo's .pipeline/.
set -euo pipefail
# Also said here: the run is detached, so the warning Python raises only reaches the log.
echo "DeprecationWarning: hive-gen's model stages (taxonomy, assignment and distillation)" \
  "are deprecated and will be removed in a later release. Ingest with hive ingest on the" \
  "assistant route, and publish through the Hive App connector." >&2
cd "$(dirname "$0")/../.."
REPO_ROOT="$(pwd)"
mkdir -p "$REPO_ROOT/.pipeline"
LOG="$REPO_ROOT/.pipeline/run-$(date -u +%Y%m%dT%H%M).log"
setsid uv run --extra r2 python -m hive.gen.run >"$LOG" 2>&1 &
echo "pipeline detached; tail $LOG"
