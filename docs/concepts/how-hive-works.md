# How Hive works

Hive splits knowledge work into three strict stages: deterministic extraction into exact records,
human-reviewed card authoring through Hive App, and deterministic serving over REST and MCP. No
LLM touches the serving path by default, and no unreviewed change reaches the corpus.

## The mental model

A Hive corpus holds two complementary layers:

- **Cards (`concepts/` and `clients/`):** Short, human-reviewed Markdown explanations of concepts,
  corrections, database objects, client memories, and client issues.
- **Exact records (`RECORDS_DIR` and the `documents/`, `mappings/`, `tables/`, and `diagrams/` folders under `clients/<client>/`):** Verbatim extractions of source
  documents, spreadsheet mappings, tables, diagrams, and API specs. Cards summarize rules and cite
  record IDs so an assistant can read the exact source row or section on demand.

External visual assets (`ASSETS_DIR`) live outside Git so binary screenshots and diagrams stay out
of repository history while remaining inspectable through `get_asset`. Generated files, such as
records and database cards, can also stay outside Git in an optional
[corpus store](../reference/corpus-store.md) with dated snapshots.

## Seed run vs Grow run

`hive ingest` runs locally beside your source folder and supports two operating modes:

- **Seed run (first corpus build):** You scan a new source folder, extract records, run `decide`
  on the escalation ladder (code -> optional calibrated Jev -> assistant -> person queue), and
  draft initial cards through Hive App. After review, publish `decisions.jsonl` into the corpus
  and compile a compact reference index with `hive ingest build-reference`.
- **Grow run (subsequent batches):** Pass `--reference` (pointing to your compiled reference index
  or corpus `ingest-runs/`) and `--reader-url` (pointing to `hive-reader`). Code reuses published
  decisions by content fingerprint, routes documents and pictures through `hive-reader`, and
  enforces `--no-prewriting-llm` by default.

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
    accTitle: No-LLM boundary before card writing on grow runs
    accDescr: Source files pass through deterministic hive ingest scan, secret masking, hive-reader extraction, and reference reuse with zero LLM calls before card writing. Only after extraction and placement does an assistant draft cards for human review in Hive App.
    subgraph det["Deterministic and local GPU · no LLM before card writing"]
        direction TB
        scan["hive ingest scan<br/>file ledger · secret masking"] --> extract["extract · extract-sheets · diagrams<br/>hive-reader · hive apispec · hive dbparse"]
        extract --> decide["decide · gaps · place · plan-splits<br/>reference reuse · --no-prewriting-llm"]
    end
    decide -->|"unsettled items"| person{{"Person queue<br/>settle and restore"}}
    decide -->|"records and placement plans"| writer["Assistant writes card drafts<br/>MCP via Hive App"]
    writer --> review{{"Human review<br/>Hive App connector"}}
    review ==>|"approved cards"| corpus[("Card corpus<br/>Git or export folder")]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class writer model
    class person,review gate
    class corpus store
```

### The no-LLM-before-card-writing boundary

When `--reader-url` is configured, `hive ingest decide` defaults to `--no-prewriting-llm`. Unsure
handler classifications and spreadsheet header questions route to the person queue, and unsure
geometric diagram edges are marked `unverified` instead of calling an LLM. Boilerplate detection
is keep-only: uncertain passages stay in the record rather than risking silent deletion. Only card
drafting uses a reasoning assistant, and every draft passes human review.

## Two stores and two doors

Hive separates durable knowledge from ephemeral work state, and exposes two distinct doors:

- **Store 1 - Corpus (knowledge):** Cards, records, and taxonomies are files, by default in Git.
  Review is a pull request or Hive App approval. History is `git log`, and rollback is
  `git revert`. With an [export folder](../reference/hive-app.md#export-folder), Hive App is the only
  place for reviewed cards: it keeps their versions, restores one through review, and writes the
  current cards to that folder. Generated files in a corpus store are outside that history; its
  snapshots record them instead.
- **Store 2 - Postgres ledger (work state):** `hive serve` keeps objectives, entries, and personal
  memories in Postgres (`LEDGER_DSN`), keyed by caller owner. Personal notes never enter shared
  knowledge without explicit promotion and human review.
- **Door 1 - Read door (`hive serve`):** Serves REST (shared cards only) and MCP (8 read-only
  retrieval tools under `TOOL_PROFILE=retrieval`, or all 17 tools under `TOOL_PROFILE=full`). It
  holds no Git write credential.
- **Door 2 - Write and review door (`hive app`):** The only supported write route. Assistants file
  drafts and corrections through `/mcp`, reviewers approve or decline them, and Hive App publishes
  approved cards to an outbox folder, a GitHub pull request or its export folder. With a
  [corpus configured](../reference/hive-app.md#serve-the-hives-corpus), the same connector also
  serves the 8 retrieval tools and web pages show the cards and records, each limited to the
  signed-in person's projects.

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
    accTitle: Two stores and two doors in Hive
    accDescr: hive serve reads the corpus and writes only the Postgres work ledger. Hive App searches and shows the corpus for signed-in people, takes assistant drafts and reviewer decisions, and publishes approved cards back to the corpus.
    agent(["Assistant or operator"]) --> serve["hive serve<br/>REST and MCP · reads corpus only"]
    agent --> app["hive app<br/>Web UI and OAuth MCP"]
    serve --> corpus[("Card corpus<br/>cards · records")]
    serve <--> ledger[("Postgres work ledger<br/>objectives · personal memory")]
    corpus -->|"search"| app
    app --> appdb[("Postgres app DB<br/>drafts · approvals")]
    app --> review{{"Human review"}}
    review ==>|"PR, outbox or export"| corpus
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class agent actor
    class corpus,ledger,appdb store
    class app boundary
    class review gate
```

## Optional semantic layer

By default, `hive serve` runs without a model (`TYPESAFE_API_KEY` empty). When an operator sets
`TYPESAFE_API_KEY`, the optional System One layer reorders the deterministic candidate union on
reads. It never invents cards, never receives client-scoped card text, redacts denylisted query
names, and degrades to the deterministic order on errors or uncalibrated models. See
[Calibrating the semantic layer](../guides/calibrating-the-semantic-layer.md).

## Product and deployment boundary

This repository contains the **engine only**. It does not contain a real corpus, host addresses,
credentials, or deployment schedules.

| In this repository (product) | In your own repositories (deployment) |
|---|---|
| The `vf-hive` package, `hive-prep` and `hive-reader` | Real corpus (`concepts/`, `clients/`, `records/`) |
| `deploy/serve/` and `examples/*.env.example` | Live `compose.yml`, proxy config, and `.env` secrets |
| Configuration schema and strict startup checks | Live URLs, API keys, and mount paths |
| Synthetic fixture corpus and evaluation harnesses | Real evaluation question sets and reports |

Because corpus paths are deployment data, settings like `CONCEPTS_DIR` and `CARD_CORPUS_ROOT`
carry no default and refuse to start when unset or invalid. `LEDGER_DSN` also has no default, and
`TOOL_PROFILE=full` refuses to start without it. See
[Where the corpus is](../reference/configuration.md#where-the-corpus-is).

## Known limitations

- **Lexical default retrieval:** `find_concepts` uses BM25F plus exact-ID matching. A query using
  terms absent from card metadata and bodies will miss. Fix card descriptions and tags first, or
  embed the cards in a sidecar index ([Using Hive alongside RAG](why-hive-over-rag.md#using-hive-alongside-rag)).
- **Client isolation is retrieval scope, not access control:** All clients sit in one corpus
  repository and callers select `client` as context. Deployments needing cryptographic or tenant
  isolation require separate corpora and separate access controls
  ([Identity, and what it is not](../guides/serving-cards.md#identity-and-what-it-is-not)).
- **`/healthz` checks process liveness only:** An empty or detached corpus mount still returns
  `{"ok":true}`. Alert on Prometheus card counts, not `/healthz`
  ([Metrics and alerts](../guides/serving-cards.md#metrics-and-alerts)).
- **The work ledger is not in Git:** Back up the Postgres database at `LEDGER_DSN` separately.
- **Legacy vendor-named env vars:** `BIFROST_*`, `DOCLING_*`, and `QWEN_*` name original tools but
  accept any compatible endpoint. Renaming them is deferred to a major version.
- **Domain vocabulary in the regime script:** The optional `hive.gen.classify_regime` helper still
  carries domain-specific vocabulary; generalising it is open work. The [example skills](../../skills/README.md) name one vendor
  because their example settings do.
- **Legacy Office formats:** `hive ingest` does not yet extract legacy `.doc`, `.xls`, and `.ppt`
  files directly; convert them to modern Office formats first.
