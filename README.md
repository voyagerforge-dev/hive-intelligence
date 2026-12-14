# Hive Intelligence

[![CI](https://github.com/voyagerforge-dev/hive-intelligence/actions/workflows/ci.yml/badge.svg?branch=main&event=push)](https://github.com/voyagerforge-dev/hive-intelligence/actions/workflows/ci.yml?query=branch%3Amain+event%3Apush)
[![Licence: Apache 2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](https://pypi.org/project/vf-hive-serve/)

Hive Intelligence was built as something different from traditional RAG - simple to understand,
operate and create, usable with AI subscriptions without having to pay for API costs, and based on
the [OKF card format](docs/concepts/cards.md).

Hive is a lightweight, **deterministic-first** retrieval layer for knowledge-card corpora: it
turns a body of documentation into a reviewed, cross-linked set of small markdown files in git,
then serves those files to any MCP or REST client. It **retrieves and ranks cards; it does not
generate answers.** By default there is no vector index, no embedding model, and no model call at
serving time; an optional, off-by-default System One layer can additionally rank retrieval
candidates as a corpus grows. The agent is the reasoning loop; Hive decides what it is allowed to
reason over.

## What it can do

- **Cards, records, visual assets, and typed links.** Each concept card holds one reviewed idea in
  git. Each card should stay under 40 KB and carries a stable path-derived id. Cards connect through a
  7-kind light ontology (`stored_in`, `exposed_by`, `configured_by`, `diagnosed_by`, `contradicts`,
  `part_of`, `needs`). Exact source content (documents, field mappings, tables, and diagrams) sits
  beside cards as structured [records](docs/reference/hive-serve.md#records). Concept cards have a
  soft source fan-in cap of 6 substantive documents. `hiveingest plan-splits` plans hub-and-child
  splits above that cap. [`hivegen-citation-lint`](docs/reference/hive-gen.md#the-citation-lint)
  checks record citations and warns above 8 documents. Optional external
  [visual assets](docs/reference/hive-serve.md#visual-assets) live outside git under `ASSETS_DIR`
  and load on demand via `get_asset`. When a card goes stale, an approved correction card overlays
  it while keeping the original readable.
- **Deterministic ingest with a no-LLM-before-card-writing boundary.**
  [`hive-ingest`](docs/reference/hive-ingest.md) runs beside source files over local MCP or CLI.
  It accounts for every file in a ledger. It flags near-duplicates with 64-bit SimHash and exact
  Jaccard similarity. It excludes credential files (including inside ZIP archives and Office
  packages) and masks secrets inside text. Hive separates **seed runs** (first run on a corpus)
  from **grow runs** (later runs on an existing corpus). Before card writing, code, decision
  reuse, local [`hive-reader`](docs/reference/hive-reader.md) models (Docling, CLIP,
  PP-DocLayoutV3, PaddleOCR-VL-1.6), and calibrated Jev settle routine decisions. That covers
  routing, pictures, screenshots, tables, and keep-only boilerplate. Unsure placements defer
  directly to the card
  writer in one pass, so an LLM writes cards only. `hive-ingest` writes no concept-card prose; its
  only corpus writes are API `dbobject` cards from `apispec --out` and, only with
  `build-links --apply`, the `links:` frontmatter block.
- **Deterministic recall and two-tier serving.** `find_concepts` combines BM25F scoring with an
  exact-identifier index that also propagates technical identifiers from cited source records.
  `get_card` stays text-only and appends bounded notices listing available source records and
  visual assets. `get_record` returns whole documents up to 16 KB inline in one call (`mode="auto"`).
  It also fetches selected sections and tables (`sections=[...]`) and formats compact Markdown or
  key-value tables. `find_records` supports card-scoped search (`card_id=...`), and
  `find_db_objects` searches schemas and API records with no model calls.
- **Two doors and one supported write route.** REST and MCP both read the corpus and write no
  cards. REST serves shared cards only. MCP also serves client context, exact records, visual
  assets, database objects, and each person's private work ledger (unless `TOOL_PROFILE=retrieval`
  enables read-only mode with no ledger). Assistants file drafts, corrections, and memory through
  the [Hive App connector](docs/reference/hive-app.md#file-notes-through-an-assistant), where
  reviewers approve them before publication. [`hive-author`](docs/reference/hive-author.md),
  [`hive-prep`](docs/reference/hive-prep.md), and [`hive-zendesk`](docs/reference/hive-zendesk.md)
  are deprecated.
- **Client isolation.** Shared knowledge serves over REST and MCP. Client-scoped memory cards,
  issue cards, source records, and visual assets resolve only through MCP with a matching `client`
  context.
- **Deterministic schema and API extensions.** [`hive-dbparse`](docs/reference/hive-dbparse.md)
  converts Oracle/DB2 DDL trees and MySQL `information_schema.COLUMNS` `.xlsx` workbooks into
  `dbobject` cards with no model. [`hive-apispec`](docs/reference/hive-apispec.md) converts OpenAPI
  3, JSON Schema, XSD, WSDL, and Postman files into `dbobject` cards with secret redaction and a
  round-trip gate.
- **Optional semantic ranking and corpus evaluation.** An off-by-default System One layer can
  reorder a deterministic candidate union on `find_concepts`. It fails open to deterministic order
  and sends only bounded, privacy-projected fields. For offline quality checks,
  [`hiveserve eval-deep`](docs/guides/evaluating-a-corpus.md) runs multi-turn evaluations over live
  retrieval tools and grades transcripts directly against raw source records.

"You do not have to choose": a card is already a chunk, so Hive also works as an ingestion stage
*in front of* an existing RAG system. If your RAG system underperforms, the cause is more often
the corpus than the ranker, and that is measurable before you change anything - see
[using Hive alongside an existing RAG system](docs/guides/alongside-rag.md).

## How it flows

On the active ingest route, [`hive-ingest`](docs/reference/hive-ingest.md) runs beside source files
over local MCP or CLI. With self-hosted [`hive-reader`](docs/reference/hive-reader.md) behind
`--reader-url`, local Docling, CLIP, PP-DocLayoutV3, and PaddleOCR-VL-1.6 convert documents and
read pictures, tables, and screenshots with zero pre-writing LLM calls. Deterministic parsers
([`hive-dbparse`](docs/reference/hive-dbparse.md) and
[`hive-apispec`](docs/reference/hive-apispec.md)) build `dbobject` cards from schemas and API
specifications with no model. An assistant writes cards and corrections through the
[Hive App connector](docs/reference/hive-app.md#file-notes-through-an-assistant), and reviewers
approve them before publication into git. [`hive-gen`](docs/reference/hive-gen.md) supplies the
card model, post-promote passes, and citation lint; its
[model stages are deprecated](docs/reference/hive-gen.md#deprecated-model-stages).
[`hive-serve`](docs/reference/hive-serve.md) reads cards, source records, and optional external
visual assets (`ASSETS_DIR`) with no model call by default. The diagram omits the deprecated tools
([`hive-prep`](docs/reference/hive-prep.md), [`hive-author`](docs/reference/hive-author.md), and
[`hive-zendesk`](docs/reference/hive-zendesk.md)).
A model is drawn dashed and lilac wherever one runs, so a path with no lilac on it calls none
([how to read the diagrams](docs/README.md#how-to-read-the-diagrams)):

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
    accTitle: Active ingest, local reading, review, and two-tier serving
    accDescr: Source files pass through hive-ingest and optional local hive-reader to build exact records and placement proposals. hive-dbparse and hive-apispec convert schemas and API specs to dbobject cards with no model. An assistant drafts cards through the Hive App connector and reviewers approve them before publication into the corpus repository. hive-serve reads cards, records, and optional external visual assets over REST and MCP, with only MCP reaching records, assets, and the Postgres ledger. System One models are key-gated.
    subgraph ingest["Ingest and exact records"]
        direction TB
        hing["hive-ingest<br/>ledger · records<br/>placement · splits"]
        hread["hive-reader<br/>Docling · CLIP<br/>PaddleOCR-VL"]
        det["hive-dbparse<br/>hive-apispec<br/>no model"]
    end
    corpus[("Corpus · git<br/>concepts/ · clients/<br/>sources/")]
    assets[("ASSETS_DIR<br/>outside git")]
    subgraph serve["hive-serve · writes no card"]
        rest["REST<br/>shared cards"]
        mcp["MCP · 18 tools<br/>records · assets<br/>work ledger"]
    end
    ledger[("Postgres<br/>ledger")]
    agent(["Assistant<br/>or agent"])
    app["Hive App<br/>connector"]
    review{{"Reviewers<br/>approve"}}
    sysone["System One<br/>key-gated"]
    hread -->|reader URL| hing
    hing -->|records| corpus
    hing -.->|images| assets
    hing -.->|proposals| agent
    det --> corpus
    corpus --> rest
    corpus --> mcp
    assets -.->|get_asset| mcp
    mcp <--> ledger
    rest --> agent
    mcp --> agent
    agent --> app --> review ==> corpus
    sysone -.-> hing
    sysone -.-> serve
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class sysone model
    class corpus,assets,ledger store
    class agent actor
    class review gate
    class app boundary
```

## The engine packages

The PyPI packages ship as **one engine at one version**. Pinning `vf-hive-serve==0.9.0` pins a
matching `vf-hive-gen` behind it, and `vf-hive-ingest` pins matching `vf-hive-gen` and
`vf-hive-apispec`. `hive-app` ships at the same engine version. `hive-reader` runs as a standalone
self-hosted container service so heavy GPU libraries stay out of the Python wheels.

### Active tools and services

| Package | Install | Does |
|---|---|---|
| `hive-ingest` | `pip install vf-hive-ingest` (after its first release) | [local ingest tools](docs/reference/hive-ingest.md): file ledger, SimHash near-duplicate scan, credential/archive checks, secret masking, published decision reuse, Jev escalation ladder, Docling document records, spreadsheet mapping/table records, local diagram/screenshot records, API records via `hive-apispec`, gap map, placement, typed link builder, and hub-and-child split planner |
| `hive-reader` | self-hosted container (`tooling/hive-reader/`) | [self-hosted reading service](docs/reference/hive-reader.md) for `hive-ingest --reader-url`: unified v1 HTTP API in front of `docling-serve`, CLIP picture triage, PP-DocLayoutV3 layout detection, PaddleOCR-VL-1.6 table and text-position reading, and shared-GPU memory arbitration (not a PyPI wheel) |
| `hive-serve` | `pip install vf-hive-serve` | [serving layer](docs/reference/hive-serve.md): serves cards over REST (shared) and MCP (cards, exact records with card-to-record notices, on-demand visual assets, database objects, exact-identifier recall, per-person work ledger), plus offline `eval-deep` |
| `hive-gen` | `pip install vf-hive-gen` | [card library and linters](docs/reference/hive-gen.md): OKF card model, 7-kind typed-link validation, shared exact-identifier index, post-promote passes (conformance, facets, index), and [citation lint](docs/reference/hive-gen.md#the-citation-lint); its [model stages are deprecated](docs/reference/hive-gen.md#deprecated-model-stages) |
| `hive-apispec` | `pip install vf-hive-apispec` (after its first release) | [API specifications to `dbobject` cards](docs/reference/hive-apispec.md) with secret redaction, a round-trip gate, and no model involved |
| `hive-dbparse` | `pip install vf-hive-dbparse` | [database schemas to `dbobject` cards](docs/reference/hive-dbparse.md): Oracle/DB2 DDL trees and MySQL `information_schema.COLUMNS` `.xlsx` workbooks with no model involved |
| `hive-app` | `pip install vf-hive-app` | [review web interface and MCP connector](docs/reference/hive-app.md): drafts, card review, read-only Notes/Overview/Contributors views, daily email digests, encrypted backups, and publication |

### Deprecated packages (kept for existing consumers)

| Package | Install | Replacement |
|---|---|---|
| `hive-prep` | `pip install vf-hive-prep` | **Deprecated**: use [`hive-ingest`](docs/reference/hive-ingest.md) ([deprecation notice](docs/reference/hive-prep.md)) |
| `hive-author` | `pip install vf-hive-author` | **Deprecated**: use the [Hive App connector](docs/reference/hive-app.md#file-notes-through-an-assistant) ([deprecation notice](docs/reference/hive-author.md)) |
| `hive-zendesk` | `pip install vf-hive-zendesk` | **Deprecated**: file notes from your assistant through the Hive App connector ([replacement workflow](docs/reference/hive-zendesk.md)) |

[![vf-hive-prep](https://img.shields.io/pypi/v/vf-hive-prep?label=vf-hive-prep)](https://pypi.org/project/vf-hive-prep/)
[![vf-hive-gen](https://img.shields.io/pypi/v/vf-hive-gen?label=vf-hive-gen)](https://pypi.org/project/vf-hive-gen/)
[![vf-hive-serve](https://img.shields.io/pypi/v/vf-hive-serve?label=vf-hive-serve)](https://pypi.org/project/vf-hive-serve/)
[![vf-hive-dbparse](https://img.shields.io/pypi/v/vf-hive-dbparse?label=vf-hive-dbparse)](https://pypi.org/project/vf-hive-dbparse/)
[![vf-hive-zendesk](https://img.shields.io/pypi/v/vf-hive-zendesk?label=vf-hive-zendesk)](https://pypi.org/project/vf-hive-zendesk/)
[![vf-hive-author](https://img.shields.io/pypi/v/vf-hive-author?label=vf-hive-author)](https://pypi.org/project/vf-hive-author/)
[![vf-hive-app](https://img.shields.io/pypi/v/vf-hive-app?label=vf-hive-app)](https://pypi.org/project/vf-hive-app/)

Installation choices: to **use** a package, `pip install vf-hive-*` from PyPI. To **develop**
the engine, clone this repository and work inside `tooling/<package>` with uv (below). To
**deploy**, install the pinned distributions in an image of your own - the example
`deploy/Dockerfile`s under `tooling/hive-serve/deploy/` and `tooling/hive-author/deploy/` (a
deprecated service, kept for existing consumers) show both routes. `hive-author` is a
**service**, not a library: nothing imports it, and it is still published because existing
deployments install it and run the `hiveauthor` console script - see
[distributing the engine](docs/architecture/engine-distribution.md).

## Quick start

Serve the bundled fixture corpus and query it - **about five minutes, no credentials of your
own, no corpus of your own, no model calls.** You need Python 3.12+, [uv](https://docs.astral.sh/uv/),
and docker or podman for one throwaway Postgres (the work ledger is a database, and `hive-serve`
refuses to start without one, on purpose).

```bash
git clone https://github.com/voyagerforge-dev/hive-intelligence.git
cd hive-intelligence/tooling/hive-serve
uv sync --extra dev

# One throwaway ledger. `docker` works identically; the container is deleted at the end.
podman run -d --rm --name hive-demo-pg \
  -e POSTGRES_USER=hive -e POSTGRES_PASSWORD=hive -e POSTGRES_DB=hive \
  -p 5433:5432 docker.io/library/postgres:16-alpine

CONCEPTS_DIR=tests/fixtures/corpus/concepts \
CLIENTS_DIR=tests/fixtures/corpus/clients \
LEDGER_DSN=postgresql://hive:hive@127.0.0.1:5433/hive \
HOST=127.0.0.1 PORT=8099 \
uv run hiveserve serve --http
```

In another terminal:

```bash
curl -s localhost:8099/healthz                       # {"ok":true}
curl -s "localhost:8099/find_concepts?q=calibration" # keyword search, no model involved
```

Then `podman rm -f hive-demo-pg` to clean up. [Getting started](docs/guides/getting-started.md)
takes the same path further - resolving cards, watching a correction attach itself, and the MCP
door - with every command verified against a clean checkout.

## Deterministic first, semantic optional

The product is the deterministic path, and the optional layer is its guest.

**Keyless by default.** With no `TYPESAFE_API_KEY` configured, serving makes no model call at
all: retrieval matches metadata, tags, facets and cached body words, ranked by rarity of matched words,
and the same query returns the same cards whether or not the layer is installed. Recall is code's
job either way: with a key, three deterministic arms are unioned and capped in code, and the only
model-dependent input is a set of facet labels that may be empty.

```mermaid
---
config:
  look: handDrawn
  handDrawnSeed: 7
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
    accTitle: Recall is code's job
    accDescr: A query reaches candidate cards through three deterministic arms. Without a key, the keyword arm alone is the result.
    q(["Query"]) --> kw["Keyword arm<br/>metadata + body words"]
    kw -->|no key configured| out["Ordered hits<br/>a plain list"]
    kw --> gr["Related-graph arm<br/>no cross-regime links"]
    q -.->|key configured| route["Facet routing<br/>one Choice per dimension"]
    route -.->|labels, or none| fb["Facet-bucket arm<br/>same taxonomy bucket"]
    kw --> union["Candidate union<br/>dedupe · cap at 60"]
    gr --> union
    fb --> union
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class q actor
    class route model
```

**When a key is set**, a System One typed-judgment model may *reorder* the deterministic
candidate union (keyword hits + related-card graph neighbours + facet bucket) - recall stays in
code. Slow, down, or uncalibrated, the read fails open to the deterministic order, and the result
says which it got in its `ranking` label. Reordering never adds or drops a candidate; the limit is
applied afterwards, in code.

```mermaid
---
config:
  look: handDrawn
  handDrawnSeed: 7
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
    accTitle: Ranking is optional and fails open
    accDescr: With a key, a System One model may reorder the union. Any failure keeps the union's deterministic order and says so in the ranking label.
    union["Candidate union<br/>built in code"] --> judge["Relevance judgment<br/>one Noul per<br/>shareable card,<br/>one request"]
    judge -->|scored| ranked["Union reordered<br/>ranking: jev"]
    judge -->|"breaker open<br/>no posture<br/>call failed<br/>nothing shareable"| kept["Union order kept<br/>ranking:<br/>deterministic_fallback"]
    ranked --> out["hits up to limit<br/>plus the label"]
    kept --> out
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class judge model
```

**Calibration is a gate, not a knob.** Jev (`jev-1.13.0`) ships with the built-in posture, a
compatibility default and not a calibration: no System One model's retrieval quality or relevance
floor has been calibrated, so no claim about Jev's retrieval quality is supported. The one
measured floor came from a local stand-in model on public data (SciFact) and says nothing about
Jev (see [calibrating the semantic layer](docs/guides/calibrating-the-semantic-layer.md)). Any
other configured model id may influence decisions only after an operator declares a calibrated
posture for it. Consequential advice (write-time) is not wired to any serving tool yet; when it
is, it will fail closed.

The full contract is in [the semantic layer section of the `hive-serve` reference](docs/reference/hive-serve.md#semantic-layer-optional-off-by-default), and what may reach a configured
provider is described under privacy below.

## Privacy posture

- **`hive-serve` cannot change the corpus.** The read path is the part exposed to the widest
  audience, so it holds no corpus credential. Contributions go to the
  [Hive App](docs/reference/hive-app.md#publish-reviewed-cards), which publishes a card only after
  reviewers approve it. `hive-serve` is not empty-handed, though: its default
  `full` tool profile holds `LEDGER_DSN`, which reaches every person's work ledger and private
  memory. The `retrieval` profile, for remote connectors, opens no ledger and needs no
  `LEDGER_DSN`. Either way, a remote deployment needs authentication in front.
- **Client-scoped content stays scoped.** Memory cards, issue cards and client records are
  reachable only through the MCP door, which carries an identity. REST never loads the clients
  tree: `POST /resolve` rejects a `client` field outright rather than answering shared-only with a
  plausible 200, and the GET routes take no client parameter at all.
- **Only bounded, permitted fields reach a configured provider.** Every semantic-layer call
  passes a privacy projection: for a shared card, only its title and description, and only on an
  explicit `shareable: true` attestation. Client-scoped text is refused structurally, and the
  caller's identity is never sent. Applying the projection is hard requirement code, and the
  exact projection and fail-open behaviour are the contract in
  [the semantic layer section of the `hive-serve` reference](docs/reference/hive-serve.md#semantic-layer-optional-off-by-default), not a promise in this file.
- **The ledger is a Postgres you run.** Work state is per-person rows in your own database; there
  is no hosted service anywhere in the system.
- **The corpus is yours.** It lives in its own repository, ships under its own terms, and is
  never distributed from here (the only cards in this repository are synthetic fixtures). See
  [the boundary](docs/architecture/product-deployment-boundary.md).

What may reach a configured provider, exactly. A card passes a per-card gate in code; a
client-scoped or un-attested card is refused before any egress, and a refusal is an outcome the
read and write paths consume, not an error:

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
    accTitle: What may reach a configured provider
    accDescr: Every semantic call passes a privacy projection in code. Client-scoped and un-attested cards are refused before any egress; only a shareable card's title and description leave. The caller's identity is never given to the layer.
    never["Never given to the layer<br/>owner id · client selector · request headers"]
    query(["Query text"]) --> pq["project_query<br/>redacts denylisted names"]
    card[("Candidate card")] --> pc["project_card<br/>per-card gate, in code"]
    pc -->|"memory · issue · id under clients/<br/>or shareable is not true"| refused["Refused<br/>nothing leaves"]
    pc -->|"shareable: true"| kept["Title + description only<br/>never body, id, client"]
    pq --> provider["Configured provider<br/>the model id in SYSTEMONE_MODEL"]
    kept --> provider
    refused -.->|on a read| stay["Card keeps its<br/>deterministic place"]
    refused -.->|on a write judgment| abstain["Abstain"]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class never boundary
    class card store
    class query actor
    class provider model
    class refused,abstain boundary
```

## Documentation

[docs/README.md](docs/README.md) is the map; the fastest entries:

- [Overview](docs/concepts/overview.md) - the problem this solves, no prior context assumed
- [Architecture](docs/concepts/architecture.md) - assistant ingest, records, two doors, two stores
- [Getting started](docs/guides/getting-started.md) - the quick start above, end to end
- [Building a corpus](docs/guides/building-a-corpus.md) - seed runs, grow runs, `hive-reader`, split planning, and citation checks
- [Serving cards](docs/guides/serving-cards.md) - two-tier serving, identity, client isolation, and the trust boundary
- [Evaluating a corpus](docs/guides/evaluating-a-corpus.md) - single-turn `run_eval` and multi-turn raw-source `hiveserve eval-deep`
- [Configuration reference](docs/reference/configuration.md) - every setting, per package
- [Distributing the engine](docs/architecture/engine-distribution.md) - what is released and how a version is cut

## Contributing

- [CONTRIBUTING.md](CONTRIBUTING.md) - how to get set up, what CI does to your pull request, and
  what a good one looks like here. It also has the decision flow for where a change belongs.
- [GOVERNANCE.md](GOVERNANCE.md) - who maintains this, how decisions are made, who cuts releases.
- [ROADMAP.md](ROADMAP.md) - where Hive is going, and what it is deliberately not doing.
- [SUPPORT.md](SUPPORT.md) - what is supported, and where to get help.
- [AGENTS.md](AGENTS.md) - the short, authoritative note on how this repository is built, tested
  and released, and on the sharp edges. Written for whoever is next in the code, human or
  otherwise.
- [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) - Contributor Covenant 2.1.
- [SECURITY.md](SECURITY.md) - the private route for a vulnerability. Please do not use a public
  issue.

## Tests

Each package is independent. From any package directory:

```
uv sync --extra dev && uv run pytest -q
```

Assertions that depend on a live corpus, on its evaluation datasets, or on the GitHub
card-submission surface skip with a stated reason when their subject is absent; in this
repository they are expected to skip. `hive-serve`'s ledger tests are the exception: they start a
real Postgres container and **fail rather than skip** when they cannot, because a skipped ledger
test reports green.

CI (`ci-ok` on every pull request and every push to `main`) also runs the repository-surface
checks in `tools/check-docs.py`: relative links, version pins against the engine version, the
released set against the issue forms, Mermaid structure and house style, and per-package
metadata; then `tools/render-diagrams.py` renders every diagram and fails one that breaks or
exceeds the width rule in [the diagram style guide](docs/reference/diagram-style.md).

## Releases and distribution

The released distributions ship as **one engine at one version**, published only from a
pushed `v*` tag, to PyPI, wheels only, over Trusted Publishing with no token stored anywhere.

There is no changelog file in this repository, deliberately. The release workflow is the record,
so what changed in a version lives where that version was actually cut:

- **[Tags](https://github.com/voyagerforge-dev/hive-intelligence/tags)** on GitHub, which has no
  GitHub Releases for Hive. Every version is an annotated tag, and its message says what changed
  and what it breaks. `git show v0.7.0` reads the same thing offline.
- **PyPI** for what is installable: [vf-hive-prep](https://pypi.org/project/vf-hive-prep/) (deprecated),
  [vf-hive-gen](https://pypi.org/project/vf-hive-gen/),
  [vf-hive-serve](https://pypi.org/project/vf-hive-serve/),
  [vf-hive-dbparse](https://pypi.org/project/vf-hive-dbparse/),
  [vf-hive-zendesk](https://pypi.org/project/vf-hive-zendesk/) (deprecated),
  [vf-hive-author](https://pypi.org/project/vf-hive-author/) (deprecated),
  [vf-hive-app](https://pypi.org/project/vf-hive-app/). `vf-hive-apispec` and `vf-hive-ingest` join
  PyPI with their first release.
- **[Distributing the engine](docs/architecture/engine-distribution.md)** is how a version is cut
  and what a consumer pins.

## What this repository is not

It contains **no deployment and no corpus**, and both omissions are deliberate.

A file that names a host, an address or a mount path describes one installation rather than the
product, so it lives with that installation. A corpus is the output of pointing Hive at a
particular organisation's documents, so it belongs to that organisation and lives in its own
repository; `hive-serve` is given a path to one at runtime.
[The boundary](docs/architecture/product-deployment-boundary.md) sets out the rule and why it is
enforced rather than encouraged.

The only cards here are the synthetic fixtures under
`tooling/hive-serve/tests/fixtures/corpus`: every card type, a curated link graph, two isolated
clients, and a wired corrections override. They deliberately carry no real-world domain
vocabulary, which is exactly what makes them a fair check that the card model is domain-neutral.

**The skills under `skills/` name a specific domain as worked examples.** Four of the six agent
skills (`hive`, `diagnose-an-issue`, `plan-an-implementation`, `learn-a-topic`) use a
warehouse-management support practice as a worked example. Their `description:` line states this.
`contribute` and `review` are generic and use the Hive App Notes connector.
Each skill teaches a general workflow: grounding answers, diagnosing issues, planning changes,
teaching topics, filing notes, and reviewing cards. Adapt those four skills to your own domain.
Nothing in the card model or the fixtures requires their vocabulary. See
[skills/README.md](skills/README.md) and
[known limitations](docs/concepts/principles.md#known-limitations).

## Licence

[Apache License 2.0](LICENSE). Use it, run it, modify it, redistribute it, build a product on
it. The licence includes an express patent grant.

**The licence covers the software, not any corpus.** A corpus belongs to whoever produced it and
ships separately; see [NOTICE](NOTICE).
