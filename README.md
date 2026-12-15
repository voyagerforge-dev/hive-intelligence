# Hive Intelligence

[![CI](https://github.com/voyagerforge-dev/hive-intelligence/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/voyagerforge-dev/hive-intelligence/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush)
[![Licence: Apache 2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://pypi.org/project/vf-hive-serve/)

Hive Intelligence was built as something different from traditional RAG: simple to understand,
operate, and create. It is usable with AI subscriptions without having to pay for API costs, and
it is based on the [OKF card format](docs/concepts/cards.md).

Hive turns source documents, database schemas, and API specs into small, human-reviewed Markdown
cards and exact source records stored in Git. It serves those cards and records to any MCP or REST
client using deterministic code. By default, serving uses no vector index, no embedding model, and
no LLM calls. Your assistant does the reasoning; Hive controls what evidence it receives.

## How it works

Hive separates corpus creation from serving. Local ingest builds exact source records, maps gaps,
and proposes card placements without using an LLM before card writing on grow runs. An assistant
drafts cards through the Hive App connector, reviewers approve them, and `hive-serve` serves the
approved corpus over REST and MCP.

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
    accTitle: Active ingest, review, and serving around one corpus
    accDescr: Source files pass through hive-ingest, hive-dbparse, and hive-apispec into a Git corpus. Assistants draft cards through Hive App for human review. hive-serve reads the corpus over REST and MCP.
    sources(["Source files"]) --> ingest["hive-ingest · hive-reader<br/>hive-dbparse · hive-apispec"]
    ingest -->|"exact records and db cards"| corpus[("Git corpus<br/>cards · records · assets")]
    corpus --> serve["hive-serve<br/>REST and MCP · no LLM default"]
    serve --> agent(["Assistant or agent"])
    agent --> app["Hive App connector<br/>drafts and corrections"]
    app --> review{{"Human review"}}
    review ==>|"approved cards"| corpus
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class sources,agent actor
    class corpus store
    class app boundary
    class review gate
```

## Quick start (60 seconds, no Docker)

Run `hive-serve` against the bundled fixture corpus in read-only retrieval mode. You need Python
3.12+ and [uv](https://docs.astral.sh/uv/). No database, no API key, and no model calls are needed.

```bash
git clone https://github.com/voyagerforge-dev/hive-intelligence.git
cd hive-intelligence/tooling/hive-serve
uv sync --extra dev

CONCEPTS_DIR=tests/fixtures/corpus/concepts \
CLIENTS_DIR=tests/fixtures/corpus/clients \
TOOL_PROFILE=retrieval \
HOST=127.0.0.1 PORT=8099 \
uv run hiveserve serve --http
```

In a second terminal, query the server:

```bash
curl -s http://127.0.0.1:8099/healthz
curl -s "http://127.0.0.1:8099/find_concepts?q=calibration"
```

Next, read [Getting started](docs/guides/getting-started.md) to add a Postgres work ledger,
connect an MCP client, and watch a correction overlay attach to a card.

## Engine packages

All Python distributions ship as **one engine at one version** from PyPI. Pinning
`vf-hive-serve==0.9.0` pins the matching `vf-hive-gen` automatically.

### Active packages

| Package | Install | Role |
|---|---|---|
| [`hive-ingest`](docs/reference/hive-ingest.md) | `pip install vf-hive-ingest` (after its first release) | Local ingest CLI and MCP server: file ledger, secret masking, record extraction, gap map, placement, splits |
| [`hive-reader`](tooling/hive-reader/README.md) | Self-hosted container (`tooling/hive-reader`) | GPU reading service beside `docling-serve`: CLIP triage, layout detection, table and screenshot OCR |
| [`hive-apispec`](docs/reference/hive-ingest.md#api-specifications) | `pip install vf-hive-apispec` (after its first release) | Deterministic API specs (OpenAPI 3, JSON Schema, XSD, WSDL, Postman) to `dbobject` records |
| [`hive-dbparse`](docs/reference/hive-ingest.md#database-schemas) | `pip install vf-hive-dbparse` | Deterministic Oracle/DB2 DDL and MySQL `information_schema` workbooks to `dbobject` cards |
| [`hive-gen`](docs/reference/hive-gen.md) | `pip install vf-hive-gen` | OKF card model, typed-link schema, facet/conformance/index passes, and `hivegen-citation-lint` |
| [`hive-app`](docs/reference/hive-app.md) | `pip install vf-hive-app` | Web UI and OAuth MCP connector for filing drafts, human review, email digests, and Git publication |
| [`hive-serve`](docs/reference/hive-serve.md) | `pip install vf-hive-serve` | Deterministic REST and MCP server for cards, records, DB objects, visual assets, and work ledger |

### Deprecated packages

Kept in the release set for existing consumers; do not use for new corpora. See
[Deprecated packages](docs/deprecated.md) for replacement workflows.

| Package | Install | Replacement |
|---|---|---|
| `hive-prep` | `pip install vf-hive-prep` | Use [`hive-ingest`](docs/reference/hive-ingest.md). |
| `hive-author` | `pip install vf-hive-author` | Use the [Hive App connector](docs/reference/hive-app.md). |
| `hive-zendesk` | `pip install vf-hive-zendesk` | File client notes through [Hive App](docs/deprecated.md#hive-zendesk). |

## Documentation

Read [docs/README.md](docs/README.md) for the full map, or pick your path:

- **Evaluate Hive (5 minutes):** [Why Hive over traditional RAG](docs/concepts/why-hive-over-rag.md), [How Hive works](docs/concepts/how-hive-works.md), and [Cards and light ontology](docs/concepts/cards.md).
- **Build and operate a corpus:** [Getting started](docs/guides/getting-started.md), [Building a corpus](docs/guides/building-a-corpus.md), [Serving cards](docs/guides/serving-cards.md), and [Evaluating a corpus](docs/guides/evaluating-a-corpus.md).
- **Look up CLI, MCP, and config:** [Configuration](docs/reference/configuration.md), [hive-ingest](docs/reference/hive-ingest.md), [hive-serve](docs/reference/hive-serve.md), [hive-app](docs/reference/hive-app.md), and [hive-gen](docs/reference/hive-gen.md).
- **Maintainers and contributors:** [Engine distribution](docs/architecture/engine-distribution.md), [Diagram style](docs/reference/diagram-style.md), [CONTRIBUTING.md](CONTRIBUTING.md), [ROADMAP.md](ROADMAP.md), [GOVERNANCE.md](GOVERNANCE.md), [SUPPORT.md](SUPPORT.md), and [SECURITY.md](SECURITY.md).

## Development and licence

Run tests inside any package directory with `uv sync --extra dev && uv run pytest -q`.
This repository holds the engine only; your corpus and deployment config live in separate
repositories. Licensed under [Apache License 2.0](LICENSE) (see [NOTICE](NOTICE)).
