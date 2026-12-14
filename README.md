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

- **Cards, records, not chunks.** One concept per card, written once, reviewed by a person,
  versioned in git, addressable by a stable id. Exact source content (documents, field mappings,
  tables and diagrams) lives beside cards as structured
  [records](docs/reference/hive-serve.md#records) that cards cite by id and
  [`hivegen-citation-lint`](docs/reference/hive-gen.md#the-citation-lint) verifies. API
  specifications become [`dbobject` cards](docs/reference/hive-apispec.md#where-to-put-the-records),
  reached through `find_db_objects` or by card id. When a card goes out of date it is corrected in
  the open by a card that overlays it, leaving the original readable. The agent sees what a human
  approved.
- **Local assistant ingest.** [`hive-ingest`](docs/reference/hive-ingest.md) runs beside the
  source files over local MCP: it accounts for every file in a folder in a ledger, excludes
  credential files (including inside ZIP archives and Office packages), masks secrets inside text,
  settles ambiguous files and judgments on an escalation ladder with Jev (`decide` and `place` need
  your Jev key once a question reaches Jev), builds Docling document records (preserving DOCX
  tracked changes as CriticMarkup and removing bloat with a removal list), native spreadsheet
  mapping and table records, diagram records with picture recovery, and maps corpus gaps to propose
  where each element belongs. It writes no concept-card prose. Its corpus writes are the API
  `dbobject` cards that `apispec` puts in its `--out` folder and, only with `build-links --apply`,
  the `links:` front-matter block of concept cards.
- **Deterministic recall.** Exact/keyword/tag/facet/graph candidate selection, privacy projection,
  hard constraints and writes all run in code, so the same request returns the same cards every
  time. Record search (`find_records`, `get_record`) and database-object search (`find_db_objects`)
  call no model.
- **Two integrating doors.** REST and MCP, and neither writes a card. REST is read-only over shared
  cards; MCP also reads records and database objects and writes each person's own work ledger and
  private memory, unless it runs the `retrieval` tool profile, which is read-only by construction.
  Contributions use a separate service: through the
  [Hive App connector](docs/reference/hive-app.md#file-notes-through-an-assistant), assistants file
  drafts, corrections and contributions, and reviewers approve them. It is the only supported write
  route; [`hive-author` is deprecated](docs/reference/hive-author.md).
- **Client isolation.** Shared knowledge over REST; client-scoped memory cards, issue cards and
  records through the MCP door, which carries an identity.
- **Deterministic extensions.** Database schemas (`hive-dbparse`) and API specifications
  ([`hive-apispec`](docs/reference/hive-apispec.md)) to `dbobject` cards, with no model involved.
  For tool-derived notes, see the [replacement workflow for deprecated
  `hive-zendesk`](docs/reference/hive-zendesk.md).
- **Optional semantic ranking.** An off-by-default System One layer that reorders a deterministic
  candidate union, fails open to it, and sends only bounded, privacy-projected fields to a
  configured provider.

"You do not have to choose": a card is already a chunk, so Hive also works as an ingestion stage
*in front of* an existing RAG system. If your RAG system underperforms, the cause is more often
the corpus than the ranker, and that is measurable before you change anything - see
[using Hive alongside an existing RAG system](docs/guides/alongside-rag.md).

## How it flows

On the active ingest route, [`hive-ingest`](docs/reference/hive-ingest.md) runs beside the source
files over local MCP to build exact source records, map corpus gaps, and propose where elements
belong; an assistant drafts cards and corrections through the
[Hive App connector](docs/reference/hive-app.md#file-notes-through-an-assistant), and approved
cards publish into the corpus repository only after reviewers approve them. Deterministic schema
and API parsers ([`hive-dbparse`](docs/reference/hive-dbparse.md) and
[`hive-apispec`](docs/reference/hive-apispec.md)) write `dbobject` cards with no
model involved. [`hive-gen`](docs/reference/hive-gen.md) supplies the card model, post-promote
passes (facets, conformance, index) and record citation lint; its
[model stages are deprecated](docs/reference/hive-gen.md#deprecated-model-stages).
[`hive-serve`](docs/reference/hive-serve.md) only reads the corpus and by default makes no model
call at serving time. Self-hosted ingest deployments can run
[`hive-reader`](tooling/hive-reader/README.md) beside `docling-serve` as the unified document and
picture reader for `hive-ingest --reader-url`. The diagram omits the legacy scripted path
([deprecated `hive-prep`](docs/reference/hive-prep.md), feeding `hive-gen`'s deprecated model
stages), the [deprecated `hive-zendesk`](docs/reference/hive-zendesk.md), and the
[deprecated `hive-author`](docs/reference/hive-author.md).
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
    accTitle: Active ingest, review, and serving around one corpus
    accDescr: Source files pass through hive-ingest for document, sheet and diagram records and placement proposals, while hive-dbparse and hive-apispec convert schemas and API specs to dbobject cards with no model. An assistant drafts cards through the Hive App connector and reviewers approve them before publication into the corpus repository. hive-serve reads cards and records over REST and MCP, with only the MCP door reaching the Postgres ledger. System One models are key-gated.
    subgraph ingest["Ingest and exact records"]
        direction LR
        hing["hive-ingest<br/>local MCP · records,<br/>gaps and placement"]
        dbp["hive-dbparse<br/>schemas to cards<br/>no model"]
        api["hive-apispec<br/>API specs to cards<br/>no model"]
    end
    corpus[("Corpus repository<br/>concepts/ · clients/ · sources/")]
    subgraph serve["hive-serve · writes no card"]
        rest["REST door<br/>shared cards"]
        mcp["MCP door<br/>18 tools · records · ledger"]
    end
    ledger[("Postgres ledger<br/>work state")]
    agent(["Assistant or agent"])
    app["Hive App connector<br/>files drafts for review"]
    review{{"Reviewers<br/>approve"}}
    sysone["System One<br/>key-gated"]
    hing -->|records copied in| corpus
    hing -.->|placement proposals| agent
    dbp --> corpus
    api --> corpus
    corpus --> rest
    corpus --> mcp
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
    class corpus,ledger store
    class agent actor
    class review gate
    class app boundary
```

## The engine packages

The packages ship as **one engine at one version**. Pinning `vf-hive-serve==0.9.0` pins a matching
`vf-hive-gen` behind it, and `vf-hive-ingest` pins matching `vf-hive-gen` and `vf-hive-apispec`.
Hive, the web interface (`hive-app`), ships at the same engine version.

| Package | Install | Does |
|---|---|---|
| `hive-ingest` | `pip install vf-hive-ingest` (after its first release) | [local ingest tools](docs/reference/hive-ingest.md): file ledger, credential/archive checks, secret masking, Jev escalation ladder, Docling document records (with DOCX tracked changes and bloat removal), spreadsheet mapping/table records, diagram records, API records via `hive-apispec`, corpus gap map and element placement |
| `hive-reader` | self-hosted container (`tooling/hive-reader/`) | [self-hosted reading service](tooling/hive-reader/README.md) for `hive-ingest --reader-url`: unified v1 HTTP API in front of `docling-serve`, CLIP picture triage, PP-DocLayoutV3 layout detection, and PaddleOCR-VL-1.6 table and text-position reading (not a PyPI wheel) |
| `hive-apispec` | `pip install vf-hive-apispec` (after its first release) | [API specifications to records](docs/reference/hive-apispec.md), with secret redaction, a round-trip check and no model involved |
| `hive-app` | `pip install vf-hive-app` | [Hive](docs/reference/hive-app.md): web interface and MCP connector for filing drafts, reviewing cards, read-only Notes/Overview/Contributors pages, daily email digests, encrypted backups and publishing approved cards |
| `hive-serve` | `pip install vf-hive-serve` | serves cards and [records](docs/reference/hive-serve.md#records) over REST (shared cards) and MCP (cards, records, db objects, per-person work ledger) |
| `hive-gen` | `pip install vf-hive-gen` | the card model, facet/conformance/index passes and [record citation lint](docs/reference/hive-gen.md#the-citation-lint); its model stages from atomic markdown to cards are [deprecated](docs/reference/hive-gen.md#deprecated-model-stages) |
| `hive-dbparse` | `pip install vf-hive-dbparse` | database schema to cards, deterministically, with no model involved |
| `hive-prep` | `pip install vf-hive-prep` | **Deprecated**: raw documents to clean atomic markdown; use [`hive-ingest`](docs/reference/hive-ingest.md) ([notice](docs/reference/hive-prep.md)) |
| `hive-zendesk` | `pip install vf-hive-zendesk` | **Deprecated**: closed support tickets to client-scoped issue cards; see the [replacement workflow](docs/reference/hive-zendesk.md) |
| `hive-author` | `pip install vf-hive-author` | **Deprecated**: files corrections and memory as issues; use the Hive App connector ([notice](docs/reference/hive-author.md)) |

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
- [Building a corpus](docs/guides/building-a-corpus.md) - assistant ingest with `hive-ingest`, plus the scripted preparation path
- [Serving cards](docs/guides/serving-cards.md) - identity, client isolation, the trust boundary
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

**The skills under `skills/` do name a domain, deliberately.** Four of the six agent skills
(`hive`, `diagnose-an-issue`, `plan-an-implementation`, `learn-a-topic`) are worked examples
written for the Manhattan WMOS/SCALE support practice Hive was first built for, and say so in their
`description:` line; `contribute` and `review` are generic and use the Hive App Notes connector.
What each one describes - how to ground an answer in cards and records, work a diagnosis, plan a
piece of work, teach a topic, file a contribution, review waiting cards - is general; the nouns in
those four are not. They ship to be adapted to your own domain. Nothing in the card model or the
fixtures requires those nouns; [skills/README.md](skills/README.md) has the detail,
and [known limitations](docs/concepts/principles.md#known-limitations) lists the vocabulary still
baked into the tooling.

## Licence

[Apache License 2.0](LICENSE). Use it, run it, modify it, redistribute it, build a product on
it. The licence includes an express patent grant.

**The licence covers the software, not any corpus.** A corpus belongs to whoever produced it and
ships separately; see [NOTICE](NOTICE).
