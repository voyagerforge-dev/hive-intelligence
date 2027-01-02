# Hive Intelligence

[![CI](https://github.com/voyagerforge-dev/hive-intelligence/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/voyagerforge-dev/hive-intelligence/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush)
[![Licence: Apache 2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://pypi.org/project/vf-hive/)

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
drafts cards through the Hive App connector and reviewers approve them. The same connector searches
the approved corpus for signed-in people, and `hive serve` serves it over REST and MCP without the
app.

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
    accDescr: Source files pass through hive ingest, hive dbparse, and hive apispec into a Git corpus. Assistants search it and draft cards through Hive App for human review. hive serve also reads the corpus over REST and MCP, without the app.
    sources(["Source files"]) --> ingest["hive ingest · hive-reader<br/>hive dbparse · hive apispec"]
    ingest -->|"exact records and db cards"| corpus[("Git corpus<br/>cards · records · assets")]
    corpus --> serve["hive serve<br/>REST and MCP · no LLM default"]
    serve --> agent(["Assistant or agent"])
    corpus -->|"search"| app["Hive App connector<br/>search · drafts · corrections"]
    agent --> app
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

Run `hive serve` against the bundled fixture corpus in read-only retrieval mode. You need Python
3.12+ and [uv](https://docs.astral.sh/uv/). No database, no API key, and no model calls are needed.

```bash
git clone https://github.com/voyagerforge-dev/hive-intelligence.git
cd hive-intelligence
uv sync --extra serve

CONCEPTS_DIR=tests/serve/fixtures/corpus/concepts \
CLIENTS_DIR=tests/serve/fixtures/corpus/clients \
TOOL_PROFILE=retrieval \
HOST=127.0.0.1 PORT=8099 \
uv run --extra serve hive serve --http
```

In a second terminal, query the server:

```bash
curl -s http://127.0.0.1:8099/healthz
curl -s "http://127.0.0.1:8099/find_concepts?q=calibration"
```

Next, read [Getting started](docs/guides/getting-started.md) to add a Postgres work ledger,
connect an MCP client, and watch a correction overlay attach to a card.

## One package, one command

Hive is one distribution, `vf-hive`, with one version and one command, `hive`. Each job is a
subcommand. Install the extra for the job you run, so a search server never installs the ingest
parsers.

| Job | Install | Command |
|---|---|---|
| [Serve cards](docs/reference/hive-serve.md) over REST and MCP | `pip install "vf-hive[serve]"` | `hive serve` |
| [Review and publish cards](docs/reference/hive-app.md) in Hive App | `pip install "vf-hive[app]"` | `hive app` |
| [Study courses](docs/reference/hive-learn.md#study-in-hive-app) in Hive App, with private progress | `pip install "vf-hive[app]"` | `hive app` |
| [Check request recipes](docs/reference/request-recipes.md) that Hive App builds from | `pip install "vf-hive[app]"` | `hive recipes` |
| [Ingest source files](docs/reference/hive-ingest.md) into records and drafts | `pip install "vf-hive[ingest]"` | `hive ingest` |
| [Parse database schemas](docs/reference/hive-ingest.md#database-schemas) | `pip install "vf-hive[dbparse]"` | `hive dbparse` |
| [Parse API specifications](docs/reference/hive-ingest.md#api-specifications) | `pip install vf-hive` | `hive apispec` |
| [Lint, index and export cards](docs/reference/hive-gen.md) | `pip install vf-hive` | `hive cards`, `hive index generate` |
| [Check a corpus, pin the engine and write skills](docs/reference/hive-corpus.md) | `pip install vf-hive` | `hive corpus` |
| [Check training courses](docs/reference/hive-learn.md) made from cards | `pip install vf-hive` | `hive learn` |
| [Snapshot the corpus store](docs/reference/corpus-store.md), generated files outside Git | `pip install vf-hive` | `hive store` |

Releases after 0.12.0 ship as `vf-hive`. To install from a checkout, run `pip install ".[serve]"`
at the repository root, with the extra for your job. Releases up to 0.12.0 shipped as separate
`vf-hive-*` distributions; [Deprecated packages](docs/deprecated.md) says how to move from them.

Two parts stay outside the package:

- [`hive-reader`](tooling/hive-reader/README.md) is a self-hosted GPU container beside
  `docling-serve`, for table, layout and screenshot reading.
- [`hive-prep`](docs/deprecated.md#hive-prep) is deprecated and stays its own distribution,
  `pip install vf-hive-prep`, until `hive ingest` reads legacy `.doc`, `.xls` and `.ppt` files.

## Documentation

Read [docs/README.md](docs/README.md) for the full map, or pick your path:

- **Evaluate Hive (5 minutes):** [Why Hive over traditional RAG](docs/concepts/why-hive-over-rag.md), [How Hive works](docs/concepts/how-hive-works.md), and [Cards and light ontology](docs/concepts/cards.md).
- **Build and operate a corpus:** [Getting started](docs/guides/getting-started.md), [Building a corpus](docs/guides/building-a-corpus.md), [Serving cards](docs/guides/serving-cards.md), and [Evaluating a corpus](docs/guides/evaluating-a-corpus.md).
- **Look up CLI, MCP, and config:** [Configuration](docs/reference/configuration.md), [hive ingest](docs/reference/hive-ingest.md), [hive serve](docs/reference/hive-serve.md), [hive app](docs/reference/hive-app.md), [hive-gen](docs/reference/hive-gen.md), [hive corpus](docs/reference/hive-corpus.md), and [hive learn](docs/reference/hive-learn.md).
- **Maintainers and contributors:** [Engine distribution](docs/architecture/engine-distribution.md), [Diagram style](docs/reference/diagram-style.md), [CONTRIBUTING.md](CONTRIBUTING.md), [ROADMAP.md](ROADMAP.md), [GOVERNANCE.md](GOVERNANCE.md), [SUPPORT.md](SUPPORT.md), and [SECURITY.md](SECURITY.md).

## Development and licence

Run the tests from the repository root with `uv sync --extra dev && uv run pytest -q`.
This repository holds the engine only; your corpus and deployment config live in separate
repositories. Licensed under [Apache License 2.0](LICENSE) (see [NOTICE](NOTICE)).
