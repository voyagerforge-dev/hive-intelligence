# Serving cards

`hive serve` serves one corpus through two doors: REST and MCP. By default it makes zero model
calls, holds no Git write credential, and does not authenticate callers itself.

## Running `hive serve`

```bash
CONCEPTS_DIR=/path/to/corpus/concepts \
CLIENTS_DIR=/path/to/corpus/clients \
RECORDS_DIR=/path/to/corpus/records \
ASSETS_DIR=/path/to/external-assets \
LEDGER_DSN=postgresql://user:password@host:5432/hive_ledger \
uv run --extra serve hive serve --http     # or --stdio for direct MCP clients
```

- `CONCEPTS_DIR` is **required** and has no default; startup fails if it is empty or missing.
- `CLIENTS_DIR` is optional; leave it empty to disable client memory and client records cleanly.
  When set, it must name a directory or startup fails.
- `RECORDS_DIR` is optional; when set, it must contain at least one product record folder or
  startup fails. Client records live under `CLIENTS_DIR` and need no extra setting.
- `ASSETS_DIR` is optional; when set, it must point to an external image directory disjoint from
  `CONCEPTS_DIR`, `CLIENTS_DIR`, and `RECORDS_DIR`, or startup fails.
- `INDEX_PATH` is optional; name a file that `hive index build` wrote to search it instead of
  parsing the folders. It holds client text when `CLIENTS_DIR` is set. See
  [Search index](../reference/hive-serve.md#search-index).
- `LEDGER_DSN` is **required** under the default `TOOL_PROFILE=full`, and ignored under
  `TOOL_PROFILE=retrieval`.

See [Configuration](../reference/configuration.md#hive-serve) for all settings.

## Deployment topology

A deployment lives in your own repository beside your corpus. Copy `deploy/serve/compose.example.yml` and
`examples/serve.env.example` into it, mount your corpus read-only, and build from source or pin
`vf-hive[serve]` from PyPI at a release after 0.12.0. See [Configuration](../reference/configuration.md#hive-serve)
for each setting.

```mermaid
---
config:
  theme: base
  fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI, Noto Sans, Helvetica, Arial, sans-serif"
  themeVariables:
    fontSize: "16px"
    primaryColor: "#f3ead6"
    primaryTextColor: "#1f2a1f"
    primaryBorderColor: "#2f5d50"
    lineColor: "#4f7f70"
    textColor: "#1f2a1f"
    edgeLabelBackground: "#fdfaf3"
    clusterBkg: "#faf6ee"
    clusterBorder: "#8a9a95"
    titleColor: "#1f2a1f"
  sequence:
    actorMargin: 24
    messageMargin: 24
    width: 120
---
flowchart TB
    accTitle: What a hive serve deployment runs
    accDescr: Agent clients reach hive serve through an authenticating proxy that strips and sets IDENTITY_HEADER. hive serve reads the mounted corpus, records, and external assets, and stores ledger state in Postgres.
    agents(["Agent clients<br/>MCP or REST"]) --> proxy["Authenticating proxy<br/>terminates TLS · sets IDENTITY_HEADER"]
    proxy --> svc["hive serve :8000<br/>loopback · no LLM default"]
    corpus[("Git corpus mount · read-only<br/>concepts/ · clients/ · records/")] --> svc
    assets[("External assets mount · read-only<br/>ASSETS_DIR")] --> svc
    svc <-->|"objectives · memory"| db[("Postgres<br/>LEDGER_DSN")]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class agents actor
    class proxy boundary
    class corpus,assets,db store
```

Cards are read live from disk, so editing a file in a mounted corpus takes effect immediately
without restarting. **Foot-gun:** if a bind-mounted host directory is deleted and recreated, the
container keeps the old inode and serves stale content until restarted.

## Identity, and what it is not

This section is about `hive serve` on its own. [Hive App](../reference/hive-app.md#serve-the-hives-corpus)
serves the same retrieval tools behind its own sign-in and limits each client folder to its
project's members.

`hive serve` trusts `IDENTITY_HEADER` (default `x-forwarded-email`); it does **not** verify
signatures, tokens, or sessions.

- **Ledger ownership only:** `IDENTITY_HEADER` sets the owner for Postgres work-ledger and
  personal-memory operations. It does not select or authorize a retrieval client.
- **One trusted organization:** Authenticated staff may select any `client` as retrieval context.
  There is no per-client authorization or multi-tenant isolation inside one corpus. Keep
  confidential client material out of shared `concepts/`. If clients need cryptographic or access
  separation, run separate corpora with separate access controls.
- **Authenticating proxy required:** Anything that reaches `hive serve`'s port can spoof
  `IDENTITY_HEADER`. Keep `HOST=127.0.0.1` unless an authenticating proxy terminates TLS, strips
  any inbound `IDENTITY_HEADER`, and sets the verified value itself.

```mermaid
---
config:
  theme: base
  fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI, Noto Sans, Helvetica, Arial, sans-serif"
  themeVariables:
    fontSize: "16px"
    primaryColor: "#f3ead6"
    primaryTextColor: "#1f2a1f"
    primaryBorderColor: "#2f5d50"
    lineColor: "#4f7f70"
    textColor: "#1f2a1f"
    edgeLabelBackground: "#fdfaf3"
    clusterBkg: "#faf6ee"
    clusterBorder: "#8a9a95"
    titleColor: "#1f2a1f"
  sequence:
    actorMargin: 24
    messageMargin: 24
    width: 120
---
flowchart LR
    accTitle: Two doors, one scope rule
    accDescr: REST serves shared cards only and rejects client parameters with 422. MCP accepts a caller-selected client as retrieval context and derives ledger owner from the trusted identity header.
    agent(["Agent client"]) --> rest["REST door<br/>shared cards only"]
    agent --> mcp["MCP door<br/>client is retrieval context"]
    rest -->|"POST /resolve with client"| rej["422 unknown field"]
    rest --> shared[("concepts/")]
    mcp --> shared
    mcp -->|"selected client only"| scoped[("clients/CLIENT/")]
    mcp -->|"IDENTITY_HEADER"| ledger[("Postgres ledger")]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class agent actor
    class shared,scoped,ledger store
    class rej boundary
```

## Two doors and client isolation

- **REST (`app.py`):** Exposes 6 routes (`GET /healthz`, `GET /metrics`, `GET /concepts`,
  `GET /find_concepts`, `GET /card/{card_id}`, `POST /resolve`). REST serves shared `concepts/`
  only and rejects a `client` field on `POST /resolve` with HTTP `422`.
- **MCP (`mcp_app.py`):** Mounted at `/mcp` over HTTP or via `--stdio`. Under `TOOL_PROFILE=full`,
  it registers 18 tools (8 retrieval, 6 work ledger, 4 personal memory). When a caller passes
  `client`, retrieval scopes strictly to shared cards plus that client's `clients/<client>/` cards,
  records, and assets. Retrieval filters out other clients' material, but `get_card` takes no
  `client` and loads any known card id, so scope is not access control. See
  [The resolver](../reference/hive-serve.md#the-resolver).

## A remote connector

When exposing `hive serve --http` at `/mcp` for a cloud assistant connector, enforce three
controls:

1. **Terminate TLS in front** (`hive serve` speaks plain HTTP).
2. **Authenticate callers at the proxy**, stripping inbound copies of `IDENTITY_HEADER`.
3. **Choose `TOOL_PROFILE` deliberately:** Set `TOOL_PROFILE=retrieval` for read-only connectors.
   It registers only the 8 retrieval tools, opens no Postgres connection, and requires no
   `LEDGER_DSN`. Remember that `retrieval` is read-only, **not** public: it still serves client
   cards when `CLIENTS_DIR` is set, so keep the authenticating proxy in front. Leave `CLIENTS_DIR`
   empty if the connector must serve shared knowledge only.

## Backing up the ledger

The Postgres database at `LEDGER_DSN` is **not in Git**. Cards rebuild from any Git clone, but
objectives and personal memories vanish without database backups. Schedule automated backups for
`LEDGER_DSN` before putting `TOOL_PROFILE=full` in production.

## Metrics and alerts

`hive serve` exposes Prometheus metrics at `GET /metrics` with no authentication; keep it internal
to your monitoring network. Metrics deliberately carry **no `client` label** and record no
per-card or per-user access counts.

| Metric | Type | Labels | Meaning |
|---|---|---|---|
| `http_requests_total` | counter | `endpoint`, `method`, `status` | Bounded to `/healthz`, `/concepts`, `/resolve`, `/card/{id}` |
| `http_request_duration_seconds` | histogram | `endpoint`, `method` | HTTP request latency |
| `mcp_tool_calls_total` | counter | `tool`, `outcome` | `outcome` is `ok` or `error` |
| `mcp_tool_duration_seconds` | histogram | `tool` | MCP tool call latency |
| `hive_corpus_cards` | gauge | `product`, `regime` | Indexed cards (recomputed at most every 30 s) |
| `hive_corpus_db_objects` | gauge | `product` | On-demand `dbobject` cards excluded from concept index |
| `hive_ledger_rows` | gauge | `table` | Postgres ledger rows (absent under `TOOL_PROFILE=retrieval`) |
| `jev_events_total` | counter | `event` | Optional semantic layer events (`request`, `select`, `degrade`, `abstain`, `hold`, `cache_hit`, `oversize`, `transient`, `permanent`, `posture`, `malformed`) |
| `jev_input_tokens_total` | counter | (none) | Optional semantic layer input tokens |

### Never alert on `/healthz` alone

`/healthz` checks process liveness only; an empty or detached corpus mount still returns
`{"ok":true}`. When a card's header cannot be read, the answer stays status `200` and
[names the card](../reference/hive-serve.md#cards-that-cannot-be-read), which search leaves out.
Alert on both corpus gauges using `or vector(0)` so a vanishing series still fires:

```yaml
- alert: HiveServeCorpusEmpty
  expr: (sum(hive_corpus_cards{job="hive_serve"}) or vector(0)) == 0
  for: 10m
  labels: { severity: critical }

- alert: HiveServeDbObjectsEmpty
  expr: (sum(hive_corpus_db_objects{job="hive_serve"}) or vector(0)) == 0
  for: 10m
  labels: { severity: critical }

- alert: HiveServeCorpusShrank
  expr: sum(hive_corpus_cards{job="hive_serve"})
        < 0.8 * sum(hive_corpus_cards{job="hive_serve"} offset 1h)
  for: 15m
  labels: { severity: warning }
```

Also alert on `up{job="hive_serve"} == 0`, 5xx rate above 5% over 5 m, and p95
`http_request_duration_seconds` above `1.5s`. When the semantic layer is enabled, watch for rising
`degrade`, `transient`, `posture`, or `malformed` counts in `jev_events_total`.
