# Getting started

Try `hive serve` against the bundled synthetic fixture corpus in 60 seconds with zero containers,
then add Postgres for the work ledger and connect an MCP client. No API keys or model calls are
needed.

## Prerequisites

- **Quick tryout (read-only retrieval):** Python 3.12+ and [uv](https://docs.astral.sh/uv/).
- **Full profile (work ledger + personal memory):** Docker or Podman for a throwaway Postgres
  instance.

## 1. Install `hive serve`

```bash
git clone https://github.com/voyagerforge-dev/hive-intelligence.git
cd hive-intelligence
uv sync --extra serve
```

## 2. Start in read-only retrieval mode (no Docker)

Set `TOOL_PROFILE=retrieval` to register the eight read-only retrieval tools with no database
connection. The bundled fixture corpus holds eight synthetic cards across two products (`widget`,
`gadget`) and two clients (`alpha`, `beta`).

```bash
CONCEPTS_DIR=tests/serve/fixtures/corpus/concepts \
CLIENTS_DIR=tests/serve/fixtures/corpus/clients \
TOOL_PROFILE=retrieval \
HOST=127.0.0.1 PORT=8099 \
uv run hive serve --http
```

## 3. Query REST and watch a correction overlay attach

In a second terminal, check liveness, list the lean index, and search:

```bash
curl -s http://127.0.0.1:8099/healthz
# {"ok":true}

curl -s http://127.0.0.1:8099/concepts | python3 -m json.tool
curl -s "http://127.0.0.1:8099/find_concepts?q=calibration"
```

`/concepts` returns only the four shared cards. Client cards stay off REST, and corrections arrive
attached to their targets rather than as top-level browse entries.

Resolve `widget/calibration-routine` to see links and corrections assemble automatically:

```bash
curl -s -X POST http://127.0.0.1:8099/resolve \
  -H 'Content-Type: application/json' \
  -d '{"ids":["widget/calibration-routine"]}' | python3 -m json.tool
```

One requested ID returns four cards:

- `widget/calibration-routine` (the requested card)
- `widget/assembly-process` and `widget/widget-registry` (linked neighbours at default `depth=1`)
- `widget/corrections/calibration-tolerance-restated` (attached automatically)

The fixture correction updates the calibration tolerance from `0.5` to `0.25` units without
editing the original card. If you temporarily change `status: approved` to `status: draft` in
`tests/serve/fixtures/corpus/concepts/widget/corrections/calibration-tolerance-restated.md` and repeat the
call, the correction disappears from `corrections`. Change it back when done.

### Verify REST refuses client scoping

REST serves shared cards only. Passing a `client` field fails loudly with HTTP `422` rather than
returning a quiet shared-only `200`:

```bash
curl -s -X POST http://127.0.0.1:8099/resolve \
  -H 'Content-Type: application/json' \
  -d '{"ids":["clients/alpha/memory/calibration-override"],"client":"alpha"}'
```

## 4. Add Postgres for the `full` profile

Stop the retrieval-only server. Under the default `TOOL_PROFILE=full`, `hive serve` refuses
to start without `LEDGER_DSN` so an empty local file never masquerades as a real ledger.

Start a throwaway Postgres container (`docker` and `podman` use the same flags):

```bash
podman run -d --rm --name hive-demo-pg \
  -e POSTGRES_USER=hive -e POSTGRES_PASSWORD=hive -e POSTGRES_DB=hive \
  -p 5433:5432 docker.io/library/postgres:16-alpine
```

Start the server in `full` profile over HTTP (which mounts MCP at `/mcp` beside REST):

```bash
CONCEPTS_DIR=tests/serve/fixtures/corpus/concepts \
CLIENTS_DIR=tests/serve/fixtures/corpus/clients \
LEDGER_DSN=postgresql://hive:hive@127.0.0.1:5433/hive \
HOST=127.0.0.1 PORT=8099 \
uv run hive serve --http
```

## 5. Connect an MCP client

For desktop and editor assistants that speak MCP over stdio, run `--stdio` instead of `--http`:

```bash
CONCEPTS_DIR=tests/serve/fixtures/corpus/concepts \
CLIENTS_DIR=tests/serve/fixtures/corpus/clients \
LEDGER_DSN=postgresql://hive:hive@127.0.0.1:5433/hive \
uv run hive serve --stdio
```

If you only want the eight read-only retrieval tools over stdio without Postgres, drop
`LEDGER_DSN` and set `TOOL_PROFILE=retrieval`.

Under `full`, MCP exposes all 18 tools:

- **Retrieval (8):** `list_concepts`, `find_concepts`, `get_card`, `resolve`, `find_db_objects`,
  `find_records`, `get_record`, `get_asset`
- **Work ledger (6):** `start_objective`, `list_objectives`, `get_objective`, `append_entry`,
  `set_status`, `record_quiz_result`
- **Personal memory (4):** `remember`, `recall`, `forget`, `promote`

Try client-scoped search through your MCP client:

| MCP call | Top results |
|---|---|
| `find_concepts(query="calibration")` | `widget/calibration-routine` |
| `find_concepts(query="calibration", client="alpha")` | `widget/calibration-routine`, `clients/alpha/memory/calibration-override`, `clients/alpha/issues/1001-tolerance-drift` |

Client `alpha` also sees its own override and issue; client `beta`'s search never returns `alpha`'s cards. You can also
call `start_objective(mode="investigate", goal="Check calibration drift")` and `list_objectives()`
to verify the Postgres ledger. Over stdio, `owner` defaults to `OKF_DEFAULT_OWNER`
(`local-operator`).

## 6. Clean up

```bash
podman rm -f hive-demo-pg
```

## Next steps

- [Building a corpus](building-a-corpus.md) - Ingest your own documents, schemas, and API specs.
- [Serving cards](serving-cards.md) - Deploy `hive serve` behind an authenticating proxy with
  `RECORDS_DIR`, `ASSETS_DIR`, and Prometheus alerts.
- [Cards](../concepts/cards.md) - Learn the OKF card format, typed links, and visual assets.
