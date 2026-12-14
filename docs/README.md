# Hive documentation

Hive Intelligence was built as something different from traditional RAG - simple to understand,
operate and create, usable with AI subscriptions without having to pay for API costs, and based on
the [OKF card format](concepts/cards.md).

Four layers, in the order most people need them.

## Concepts

Read these to understand what Hive is and why it is shaped the way it is.

| | |
|---|---|
| [Overview](concepts/overview.md) | the problem, seed runs versus grow runs, the no-LLM-before-card-writing boundary, and who Hive is for |
| [Cards](concepts/cards.md) | the OKF card format: five types, 7-kind light ontology, 40 KB card discipline, source fan-in cap, and visual assets |
| [Architecture](concepts/architecture.md) | `hive-ingest`, self-hosted `hive-reader`, two-tier serving (cards, records, assets), two doors, and two stores |
| [The pipeline, end to end](concepts/pipeline.md) | seed runs, grow runs, decision-record reuse, Jev safety, ingest guards, serving, and the deprecated scripted route |
| [Principles](concepts/principles.md) | the decisions that constrain everything else |

## Guides

Task-shaped. Each one is something you actually want to do.

| | |
|---|---|
| [Getting started](guides/getting-started.md) | serve the fixture corpus and query it |
| [Alongside an existing RAG system](guides/alongside-rag.md) | use Hive as an ingestion stage, and measure whether your problem is recall or ranking |
| [Building a corpus](guides/building-a-corpus.md) | end-to-end walkthrough of seed runs, grow runs, `hive-reader`, `plan-splits`, and `hivegen-citation-lint` |
| [Serving cards](guides/serving-cards.md) | two-tier serving (`CONCEPTS_DIR`, `RECORDS_DIR`, `ASSETS_DIR`), `get_card` notices, `get_record`, exact-ID recall, identity, and trust boundary |
| [Evaluating a corpus](guides/evaluating-a-corpus.md) | single-turn `run_eval` and multi-turn raw-source `hiveserve eval-deep` with isolation and spend guards |
| [Calibrating the semantic layer](guides/calibrating-the-semantic-layer.md) | measure the relevance floor on your own questions before claiming the model helps |
| [Corrections and memory](guides/corrections-and-memory.md) | keeping a corpus true over time |
| [Database objects](guides/database-objects.md) | Oracle/DB2 DDL trees and MySQL `information_schema.COLUMNS` workbooks to cards without a model |
| [Issue journal](guides/issue-journal.md) | **deprecated importer** - support tickets to client-scoped issue cards; see the [replacement workflow](reference/hive-zendesk.md) |

## Reference

Look things up here.

| | |
|---|---|
| [Configuration](reference/configuration.md) | every setting, per package and service, with defaults |
| [Metrics](reference/metrics.md) | everything on `/metrics`, and what to alert on |
| [Diagram style](reference/diagram-style.md) | the house style every Mermaid block follows, and the checks that enforce it |
| [hive-ingest](reference/hive-ingest.md) · [hive-reader](reference/hive-reader.md) · [hive-apispec](reference/hive-apispec.md) | local ingest (ledger, SimHash dedup, decision reuse, Jev safety, records, placement, split planning, typed links), the self-hosted reading service, and API specs |
| [hive-app](reference/hive-app.md) · [hive-serve](reference/hive-serve.md) | review and publication (Hive App web UI and MCP connector) and serving cards, records, and visual assets |
| [hive-gen](reference/hive-gen.md) · [hive-dbparse](reference/hive-dbparse.md) | card model, 7-kind links, exact-ID index, post-promote passes, citation lint (`hive-gen` model stages deprecated), and database schemas to cards |
| [hive-prep](reference/hive-prep.md) *(deprecated)* · [hive-author](reference/hive-author.md) *(deprecated)* · [hive-zendesk](reference/hive-zendesk.md) *(deprecated)* | deprecated packages kept for existing consumers |

`hive-author` is deprecated and planned for removal in a later release. The only supported write
route is the [Hive App connector](reference/hive-app.md#file-notes-through-an-assistant):
assistants file drafts, corrections and contributions through it, and reviewers approve them.

## Architecture decisions

| | |
|---|---|
| [Product and deployment boundary](architecture/product-deployment-boundary.md) | what belongs in this repository, and what does not |
| [Distributing the engine](architecture/engine-distribution.md) | what is released, how a version is cut, and what a consumer pins |

## Project policies

The repository-level governance, support and roadmap pages ship beside this index; they
are where the docs map's reader lands for "who decides" and "what comes next".

| | |
|---|---|
| [Governance](../GOVERNANCE.md) | who decides, maintainer powers, how a decision is made |
| [Support](../SUPPORT.md) | what the distributions support, how to get help |
| [Roadmap](../ROADMAP.md) | where the engine is today and what is deliberately not planned |

## How to read the diagrams

Every diagram in these pages answers one question, named in its accessibility title, and uses the
same six node roles: shape and colour say what runs where, and an unmarked node is deterministic
code. A model is drawn dashed and lilac, so a path with no lilac on it calls no model; a person's
decision is an amber hexagon; a dotted edge exists only when a key is configured or a signal may
be empty; a thick edge is a write that passes human review. The rules, and the checks that enforce
them, are in [the diagram style guide](reference/diagram-style.md).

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
    accTitle: How to read Hive diagrams
    accDescr: Six node roles, each with its own shape and colour, and three edge kinds.
    code["Deterministic code<br/>rectangle · cream"] -->|"solid: always, in code"| gate{{"Human gate<br/>hexagon · amber"}}
    gate -.->|"dotted: only with a key"| model["Model<br/>dashed · lilac"]
    store[("Store<br/>cylinder · slate")] ==>|"thick: passes human review"| boundary["Trust boundary<br/>thick · terracotta"]
    boundary --- actor(["Person or agent<br/>stadium · grey"])
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class gate gate
    class model model
    class store store
    class boundary boundary
    class actor actor
```

---

## What belongs here, and what does not

This repository documents **the product**. Documentation about applying Hive to a particular
domain belongs with that deployment.

The dividing line is the one that governs the code: documentation of a **mechanism** is here,
documentation of an **application** of that mechanism is not. The card pipeline, the facet model
and the resolver are mechanisms. Distilling one vendor's product manuals, or the runbook for one
organisation's servers, is an application.

So you will not find a host name, an IP address, a client name or a deploy procedure anywhere in
these pages. If you find one, it is a bug worth reporting.

## A note on names

**OKF** is the card format: a small specification of what a card file looks like, covering the
frontmatter keys, the five types, and the `okf_version` field. Cards written by Hive are readable
by anything that understands OKF, and Hive can serve OKF cards it did not produce.

**Hive** is the system that produces and serves them.

The distinction is practical. Anything below that says *OKF* describes the file format and is a
statement about data. Anything that says *Hive* describes software. Where `okf_` prefixes survive
in configuration keys and metric names they predate the split and are kept deliberately, because
renaming them breaks running deployments and existing dashboards; the
[configuration reference](reference/configuration.md) flags each one.
