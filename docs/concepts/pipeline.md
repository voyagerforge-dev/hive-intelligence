# The pipeline, end to end

How a raw vendor document becomes a grounded answer inside an agent. This is the long-form
reference: every stage, every gate, and the mechanisms layered on top of them.

[Architecture](architecture.md) is the short version. Read that first if you want the shape;
read this when you need to know how a stage actually works.

Diagrams are [Mermaid](https://mermaid.js.org/), render inline on GitHub, and follow
[the diagram style guide](../reference/diagram-style.md): one question each, six node roles, and a
model drawn dashed and lilac wherever one runs.

## Contents

1. [The big picture](#the-big-picture)
2. [Design principles](#design-principles)
3. [Assistant ingest and records (`hive-ingest`)](#assistant-ingest-and-records-hive-ingest)
4. [Legacy scripted Stage 1: document preparation (`hive-prep`)](#stage-1-document-preparation)
5. [Legacy scripted Stage 2: card creation (`hive-gen`)](#stage-2-card-creation)
6. [The layers on top](#the-layers-on-top)
7. [Stage 3: serving](#stage-3-serving)
8. [The two stores](#the-two-stores)
9. [End to end, one thread](#end-to-end-one-thread)

## The big picture

Hive turns a pile of raw documentation into a **curated, cross-linked knowledge base of concept
cards and exact source records in git**, and serves both to an agent, with a per-person **work
ledger** underneath.

On the **active ingest route**, [`hive-ingest`](../reference/hive-ingest.md) runs locally beside
the source files over MCP to scan every file into a ledger, build exact records (documents, field
mappings, tables and diagrams), turn API specifications into `dbobject` cards via
[`hive-apispec`](../reference/hive-apispec.md), map corpus gaps, and propose where elements
belong. An assistant drafts cards and corrections through the
[Hive App connector](../reference/hive-app.md#file-notes-through-an-assistant), reviewers approve
them before publication, and [`hive-serve`](../reference/hive-serve.md) serves the corpus.

The older three-stage scripted pipeline - [`hive-prep`](../reference/hive-prep.md) (deprecated,
kept for existing scripted runs) feeding [`hive-gen`](../reference/hive-gen.md)'s
[deprecated model stages](../reference/hive-gen.md#deprecated-model-stages) - remains documented in
[Stage 1](#stage-1-document-preparation) and [Stage 2](#stage-2-card-creation) below for existing
consumers. `hive-gen`'s card model, post-promote passes (facets, conformance, index) and
`hivegen-citation-lint` remain active on both routes.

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
    accTitle: Active ingest, review, and serving pipeline
    accDescr: Raw source files pass through hive-ingest into exact records and placement proposals. An assistant drafts cards through the Hive App connector for human review, and approved cards plus records live in git. hive-serve reads cards and records over REST and MCP, and reads and writes per-owner work state in Postgres.
    raw["Raw source files<br/>DOCX · PDF · XLSX · PPTX · VSDX · APIs"]
    subgraph I["hive-ingest · local MCP"]
        i1["scan · credential & secret checks ·<br/>records · gap map · placement"]
    end
    records[("Exact records<br/>docs · sheets · diagrams")]
    app["Hive App connector<br/>drafts filed for review"]
    review{{"Reviewers<br/>approve"}}
    corpus[("Corpus in git<br/>concepts/ · clients/ · sources/")]
    subgraph S["hive-serve · serving"]
        s1["REST door · MCP door"]
    end
    agent(["An MCP or REST client<br/>the agent loop"])
    ledger[("Postgres work ledger<br/>per-owner state")]
    raw --> I --> records
    records -.->|copied in| corpus
    records -.->|placement proposals| agent
    agent --> app --> review ==> corpus
    corpus --> S --> agent
    S <-->|read/write work| ledger
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class records,corpus,ledger store
    class app boundary
    class review gate
    class agent actor
```

**The whole thing is LLM-free at serving time by default.** The agent is the reasoning loop, and
with no `TYPESAFE_API_KEY` configured the serving path makes no model call at all. An *optional*,
key-gated semantic layer may make bounded typed-judgment calls (TypeSafe System One) to rank
retrieval candidates; it is off unless a key is set, it never egresses client-sensitive text, and it
fails open to the deterministic path, so the keyless, portable serving mode is always available. The
model id is opaque - any id the TypeSafe System One API accepts can be configured - and a model
without a declared calibration posture never influences decisions (the labelled deterministic
fallback / abstention split applies). See
[hive-serve](../reference/hive-serve.md#semantic-layer-optional-off-by-default).

## Design principles

| Principle | What it means in practice |
|---|---|
| **Portable** | No SaaS knowledge product, no external index. A model gateway and a document converter, both swappable by configuration. |
| **Git is the system of record** | Cards are plain markdown. Curation gates are pull requests and diffs. Zero infrastructure, auditable, and readable without Hive. |
| **The model proposes, a human disposes, git records** | Every model stage writes a *reviewable artifact* and stops. Nothing reaches the corpus without a human flip. |
| **LLM-free serving (by default)** | With no key configured the serving layer calls no model: it retrieves cards and records work state. An optional, key-gated semantic layer may rank candidates with bounded typed-judgment calls, never touching client-sensitive text and failing open to this path. |
| **Two clean stores** | Knowledge is read-only versioned git. Work state is mutable per-person rows in Postgres. Never mixed. |
| **Small and recoverable** | One new piece of infrastructure, a Postgres database, which is one your platform already knows how to back up. The text conversion tier needs no GPU; see [conversion tiers](../reference/hive-prep.md#conversion-tiers) for what happens when the vision tier is unavailable. |

## Assistant ingest and records (`hive-ingest`)

**Goal:** account for every file in a folder, extract checked, secret-masked **records**, map
corpus gaps, and propose where each element belongs. Paired with
[`hive-reader`](../reference/hive-reader.md), this path makes zero pre-writing LLM calls.
`hive-ingest` never writes concept-card prose. Its only corpus writes are API `dbobject` cards
from `apispec --out` and, only with `build-links --apply`, the `links:` frontmatter block.

**Packages and services:** `tooling/hive-ingest` (module `hiveingest`, CLI/MCP `hiveingest`),
`tooling/hive-reader` (self-hosted container service behind `--reader-url`), and
`tooling/hive-apispec` (module `hiveapispec`, CLI `hiveapispec`).

### Seed runs, grow runs, and the no-LLM-before-card-writing boundary

Hive distinguishes two ingest modes:

- **Seed run:** the first substantial run for a new corpus or subject, with no prior cards or
  published decision records. Code, local `hive-reader` classifiers, and calibrated Jev settle
  routing, picture triage, table grids, screenshot reading, and keep-only boilerplate. Unsure
  placements defer directly to `pending_changes` so the card writer selects the target and drafts
  the card in one pass. The resulting cards and published `decisions.jsonl` become the corpus
  reference point.
- **Grow run:** any subsequent run adding new documents, updates, memories, or corrections on top
  of existing corpus content. Run `hiveingest build-reference` to compile published
  `decisions.jsonl` files into a compact per-kind reference index (zero raw text, OCR prose,
  file paths, or secrets). Then pass `--reference` to `diagrams`, `decide`, and `place`.

When `--reader-url` points at `hive-reader`, `decide` disables the pre-writing LLM by default
(`--no-prewriting-llm`). Local CLIP triages pictures, and PaddleOCR-VL-1.6 plus PP-DocLayoutV3
reads tables and screenshots. Flat diagrams save as `labels-only` records with `#edges` marked as
a gap (paired with on-demand `get_asset`). Unsure boilerplate stays kept (`bloat-safe-keep`).
Unsure handler and sheet questions go to the person queue, and unsure geometric edges stay marked
`unverified`. Only the card-writing step uses an LLM.

### How the ingest steps work

1. **Scan, SimHash near-duplicates, credentials, and file ledger (`scan` / `scan_folder`).**
   `scan` walks every entry without following symlinks and hashes content. It excludes credential
   files (including inside ZIP archives and Office packages) before any handler sees them. It
   detects formats by content, routing unencrypted MySQL `information_schema.COLUMNS` `.xlsx`
   workbooks to `dbobject`, and applies optional `hive-ingest-routing.toml` pins. It flags exact
   and near-duplicate pairs using 64-bit SimHash (`blake2b`) and exact shingle Jaccard similarity
   (default 0.85) without deleting any file. Finally, it enforces a ledger gate.
2. **Decision-record reuse and calibrated Jev ladder (`build-reference`, `decide`, `replay-calibrate`, `queue`, `settle`).**
   In a grow run, `--reference` matches durable content fingerprints under strict authority order
   (`person > claude > jev > code`). Fingerprints include exact SHA-256, 64-bit dHash for
   pictures, 64-band MinHash for boilerplate, and canonical hashes for other kinds. Higher
   authority and person `restore` corrections cancel stale lower-authority answers; near or
   perceptual matches settle only non-destructive choices (`keep` for bloat, `content` for
   pictures). Remaining open questions run through deterministic code, local CLIP (if configured),
   and calibrated Jev. `decide` and `place` require an exact calibrated Jev model id (default
   `jev-1.13.0`) with per-kind confidence floors and `alone` allowlists. Boilerplate is strictly
   keep-only (`bloat-safe-keep`), and transcribed-text review never settles `wrong` alone. Measure
   candidate Jev releases offline with `hiveingest replay-calibrate` (20-item zero-disagreement bar
   per kind). Nine standing rules settle recurring disagreements automatically; only
   `disagreement`, `failed-check`, `card-override`, and `unhandled-file` reach the person queue.
3. **Exact records and PDF cleaning (`extract`, `extract-sheets`, `diagrams`, `apispec`).**
   - **Document records**: Docling (via `hive-reader` or local fallback) reads DOCX, PPTX, PDF,
     HTML, Markdown, and plain text. Pinned `.json` files extract verbatim into code-block records
     without Docling. DOCX tracked changes stay as CriticMarkup, and browser-PDF exports clean
     code gutters and spaced technical identifiers (`pdf_clean.py`). Secrets mask as `[masked]`,
     and `record.yaml` precomputes `text_bytes` and up to 8 technical `anchors`. Bloat is removed
     with a restorable removal list (`hiveingest restore`).
   - **Mapping and table records**: native XLSX/CSV readers preserve every cell, formula, format,
     link, comment, and hidden row or column. Each field stays in one row with its mapping values,
     verified against a second read.
   - **Diagram and screenshot records**: code reads VSDX and PPTX shapes/connectors and EMF/WMF
     text. With `hive-reader`, local CLIP triages pictures, and PaddleOCR-VL-1.6 extracts table
     grids and reads screenshots via `Spotting:` with deterministic chrome stripping. The reader
     accepts only `finish_reason == "stop"` and falls back to Docling OCR otherwise. Flat diagrams
     save as `labels-only` records.
   - **API specifications**: `hive-apispec` turns OpenAPI 3, JSON Schema, XSD, WSDL, and Postman
     files into `dbobject` cards. It applies secret redaction and an independent round-trip check.
     Callers reach these cards through `find_db_objects` or by card id.
4. **Gap map, placement completeness, split planning, and typed links (`gaps`, `place`, `plan-splits`, `changes`, `write`, `build-links`).**
   `gaps` scans the corpus for missing or thin taxonomy topics, API gaps, open questions, eval
   gaps, and uncited records. `place` offers secret-masked card body excerpts (omitting code blocks
   and withholding credential-like cards). Any element Jev does not settle goes directly to
   `pending_changes`, so the card writer picks the target and writes the change in one pass.
   `coverage`, `place`, and `write` report `extracted_records`, `placed_records`,
   `placement_complete`, and `unplaced_documents` so partial placement cannot silently pass. When
   a concept exceeds 6 substantive documents (ignoring stubs under 400 bytes), `plan-splits`
   generates zero-ML TF-IDF Ward split plans with zero persisted embeddings. `build-links` proposes deterministic 7-kind typed links (`--apply` writes only
   `links:`). Assistants draft cards and file them through the
   [Hive App connector](../reference/hive-app.md#file-notes-through-an-assistant) for human review.

Module-level detail: [hive-ingest reference](../reference/hive-ingest.md),
[hive-reader reference](../reference/hive-reader.md), and
[hive-apispec reference](../reference/hive-apispec.md).

## Stage 1: document preparation

> **Deprecated.** `hive-prep` is deprecated and planned for removal in a later release; it remains
> published for existing scripted runs. For new setups, use
> [hive-ingest](#assistant-ingest-and-records-hive-ingest).

**Goal:** take a folder of raw, messy vendor documents and produce **atomic markdown**, one clean
single-topic file per source, labelled with metadata, for scripted runs.

**Package:** `tooling/hive-prep` (module `hiveprep`, CLI `hiveprep`).

The pipeline, short form:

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
    accTitle: Stage 1, short form
    accDescr: scan, dups, curate and validate-plan lead to gate 1, where a person reviews the plan. dedup-formats, normalize and route lead to gate 2, where a person reviews the routing tally. transform, stamp and validate-atomic follow. Only curate involves a model.
    scan["scan"] --> dups["dups"] --> curate["curate"] --> vplan["validate-plan"]
    vplan --> gate1{{"Gate 1<br/>a person reviews the plan"}}
    gate1 --> dedup["dedup-formats"] --> normalize["normalize"] --> route["route"]
    route --> gate2{{"Gate 2<br/>a person reviews the tally"}}
    gate2 --> transform["transform"] --> stamp["stamp"] --> vatomic["validate-atomic"]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class curate model
    class gate1,gate2 gate
```

### The flow

The governing idea: **put the intelligence up front in one reviewable file, then let deterministic
code do the rest.** A single model pass decides *what to keep and how to label it*. Everything
after it is repeatable code operating on an approved plan.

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
    accTitle: Stage 1 in detail
    accDescr: Deterministic scan and dups steps inventory the raw tree. One model pass, the curation agent, proposes curation.yaml; validate-plan checks it and a person reviews it at gate 1. dedup-formats, normalize and route are code; a person reviews the routing tally at gate 2. transform, stamp and validate-atomic produce atomic markdown; transform routes each document to a text tier, a vision model or passthrough.
    raw["Raw docs subtree"] --> scan["scan, writes inventory.csv<br/><i>deterministic</i>"]
    scan --> dups["dups, writes dups.yaml<br/><i>SHA-256 byte-identical groups</i>"]
    dups --> curate["curation agent<br/>writes curation.yaml<br/><i>include/exclude + labels</i>"]
    curate --> vplan["validate-plan<br/><i>enum + path checks</i>"]
    vplan --> gate1{{"Gate 1<br/>a person reviews the plan"}}
    gate1 --> dedup["dedup-formats<br/><i>collapse .doc/.docx variants</i>"]
    dedup --> norm["normalize to PDF<br/><i>LibreOffice; strike-trim .docx</i>"]
    norm --> route["route<br/><i>GPU-free tier precheck</i>"]
    route --> gate2{{"Gate 2<br/>a person reviews the<br/>text/vision/passthrough tally"}}
    gate2 --> transform["transform, strips boilerplate<br/>writes atomic/*.md"]
    transform --> stamp["stamp<br/><i>platform/product/version/doc_type</i>"]
    stamp --> vatomic["validate-atomic<br/><i>slugs/enums/relations</i>"]
    vatomic --> out[("atomic markdown")]
    subgraph T["transform · 3-way router"]
        direction LR
        tt["text tier<br/><b>Docling</b><br/>falls back to pymupdf4llm (local)"]
        tv["vision tier<br/><b>a VLM</b><br/><i>scans / diagrams</i>"]
        tp["passthrough<br/><i>.vm/.xsd/.sql… fenced as-is</i>"]
    end
    transform -.uses.-> T
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class curate,tv model
    class gate1,gate2 gate
    class out store
```

**Three kinds of actor**, and it helps to know which is which:

| Actor | Good at | Where |
|---|---|---|
| **A model** (the curation agent) | judgment, reading content | **curate**: what to keep, how to label it |
| **Deterministic code** | repeatable, free | scan, dups, validate, dedup, normalize, transform, stamp |
| **You** | approval, accountability | the two review gates |

**The curation agent is deployment-supplied.** Hive ships the mechanism; the agent that makes the
judgment call knows a particular corpus's vocabulary, so it lives with that corpus. See
[building a corpus](../guides/building-a-corpus.md).

### The converter, in detail

`transform.py` profiles each normalized PDF (average characters per page, image dominance) and
**routes** it:

- **Text-rich** goes to the **text tier**: the file is sent to **Docling** (best tables and
  layout), falling back to local `pymupdf4llm` on any failure, so the pipeline still runs with no
  GPU.
- **Image-dominant**, a scan or a screenshot-heavy deck, goes to the **vision tier**: each page is
  rendered and described by an OpenAI-compatible VLM. Most born-digital corpora barely touch this
  tier; it is the fallback for scanned material.
- **Already-text formats** (`.vm`, `.xsd`, `.xml`, `.json`, `.sql`, `.properties`) go to
  **passthrough**: fenced into markdown as-is.

Immediately before an atomic file is written, output from the **text and vision tiers** (never
passthrough, because you do not regex-scrub fenced code) passes through the **boilerplate
stripper**: tunable YAML rules that remove copyright lines, trademark notices, confidentiality
banners, "Page X of Y" footers, and table-of-contents dot leaders. Rules are scoped to footer and
header *form* so they cannot delete real prose.

That is separate from strike-trimming, which removes tracked-change text earlier, at the `.docx`
level, inside `normalize`.

Every atomic file records how it was made:

```yaml
---
title: "Platform Architecture"
slug: platform-architecture
topic: platform architecture
doc_type: technical-spec        # a closed, validated vocabulary
version: unknown
product: EXAMPLE
platform: EXAMPLE_PLATFORM
source_doc: "Platform_Architecture.pptx"
extracted_via: text             # text | vision | passthrough
status: active
---
```

Module-level detail: [hive-prep reference](../reference/hive-prep.md).

## Stage 2: card creation

> **Model stages deprecated.** Taxonomy, assignment and distillation are for existing consumers; the
> post-promote passes stay. See [what is deprecated and what replaces
> it](../reference/hive-gen.md#deprecated-model-stages).

**Goal:** distil atomic markdown into **concept cards**, one card per concept, cross-linked.

**Package:** `tooling/hive-gen` (module `hivegen`). Concept-centric and gate-aware: it does one
stage, writes a reviewable artifact, and stops.

### The flow, three gates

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
    accTitle: Stage 2, three gates
    accDescr: load reads atomic markdown into Doc objects. propose_taxonomy asks the model for a concept list, which a person edits at gate 1. assign_docs and distill_concept are model calls that write one draft card per concept; a person reviews and approves drafts at gate 2. promote validates them, and gate 3 lets only approved and valid cards land in concepts.
    atomic[("atomic markdown<br/>ATOMIC_DIR")] --> load["load, one Doc per file<br/><i>area / SLICE_AREA filter</i>"]
    load --> tax["propose_taxonomy<br/>writes taxonomy.&lt;area&gt;.draft.yaml"]
    tax --> g1{{"Gate 1<br/>edit, save as taxonomy.&lt;area&gt;.yaml"}}
    g1 --> assign["assign_docs<br/>each doc to one concept, or 'exclude'"]
    assign --> distill["distill_concept<br/>concept + its docs to one card"]
    distill --> drafts[("drafts/*.md<br/>status: draft")]
    drafts --> g2{{"Gate 2<br/>review, flip status: approved"}}
    g2 --> promote["promote<br/><i>validate frontmatter + cross-links</i>"]
    promote --> g3{"Gate 3<br/>only approved + valid land"}
    g3 --> cards[("concepts/**.md · git")]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class tax,assign,distill model
    class g1,g2 gate
    class atomic,drafts,cards store
```

- **Load** reads atomic markdown into a source-agnostic `Doc {id, name, text}`. The **slice lever**
  is the area registry plus the `SLICE_AREA` setting: distillation runs one functional area at a
  time, so a corpus is built area by area rather than all at once.
- **Taxonomy** asks the model for a fine-grained list of concepts. **Gate 1: you curate what
  concepts exist.** This is the highest-leverage gate in the system, because getting the concept
  list right is most of getting the corpus right, and a list of titles is far cheaper to fix than a
  directory of distilled prose.
- **Assign** classifies each document into exactly one concept, or `exclude`.
- **Distill** concatenates a concept's assigned documents and produces `{title, description, tags,
  related, body}`. The `related` ids are **constrained to the real taxonomy**, so links cannot be
  hallucinated. Output lands in `drafts/` as `status: draft`. **Gate 2: you review and flip.**
- **Promote** validates required frontmatter and [card links](../reference/hive-gen.md#promotepy),
  then moves valid approved drafts into `concepts/`. **Gate 3: only approved and valid land.**

Which model runs each step is configuration. See the
[configuration reference](../reference/configuration.md).

### The card, anatomy

A card is markdown with frontmatter and curated prose. The frontmatter makes it a node in a graph:
[`links:` and `related:`](cards.md#links-and-citations) give the edges, `sources:` gives the provenance.

```yaml
---
type: concept
title: Replenishment Logic, Excess Wave Need Processing
description: Logic for moving inventory from reserve to pick locations during a wave…
tags: [replenishment, wave, pick-location]
resource: /card/example/base-replenishment-logic   # a PATH, not a host
sources:
  - kind: vendor-doc
    ref: example-2013-replenishment-logic.md        # traces back to the atomic source
related:
  - example/shipping-wave-replenishment-subprocess  # path-id edges into the graph
  - example/replenishment-process-flow
distilled_at: '2026-06-30'
timestamp: '2026-06-30'
status: approved
product: example                                    # facets: selection and isolation
platform: example-platform
version: ['2018', '2020']
---

## Overview
…self-contained, reusable prose (the bulk of the value)…

## Related
- [Shipping Wave Replenishment Subprocess](/example/shipping-wave-replenishment-subprocess.md)

# Citations
1. `example-2013-replenishment-logic.md`
```

The card lives at **`concepts/<product>/<id>.md`** and **its concept id is that path**. `## Related`
and `# Citations` are regenerated from the frontmatter, so the graph and the provenance are visible
to any OKF consumer, not only to `hive-serve`.

> **`resource` is a path by default, deliberately.** A card outlives any one deployment's hostname.
> One corpus was written with absolute URIs and every card had to be rewritten when the deployment
> changed domains. Override with `CARD_BASE_URL` only where absolute URIs are genuinely needed, and
> expect to pay that rewrite next time.

### Post-promote: facets, conformance, citation lint, index

Promotion (or publication from Hive App) lands cards in `concepts/<product>/`, and deterministic,
**idempotent, LLM-free** passes keep the corpus servable-ready:

| Step | Runs | What it does |
|---|---|---|
| **Facet stamp** | `scripts/product_facet_apply.py` | stamps `product`, `platform`, `version` onto the product's cards |
| **Version facet** | `scripts/version_apply.py` | derives `version` from source-reference years. No model, no gate |
| **Regime facet** | `scripts/regime_apply.py` | stamps a within-product either-or facet from a human-reviewed classification; drives the cross-regime expansion guard |
| **Conformance** | `hivegen-conformance-pass` | sets `resource`, adds `timestamp`, regenerates `## Related` and `# Citations` |
| **Citation lint** | `hivegen-citation-lint` | resolves every record id cited in `sources:` and flags records whose newest version changed; warns when a concept card cites more than 8 substantive documents |
| **Index** | `hivegen-index-generate` | writes the root and per-product `index.md` progressive-disclosure listings |

This takes the corpus from *formally* conformant (parseable frontmatter) to *idiomatically*
conformant: path-id identity, a graph expressed as inline links, citations, and a spec-shaped
index. Every pass is idempotent, so re-running leaves conformant cards untouched.

**Optional, key-gated: the closed-taxonomy facet pass.** One further pass is a model pass, not an
LLM-free one, and is off by default: `hivegen-facet-pass` classifies each concept card against the
closed facet taxonomy (one System One Choice per dimension) and stamps a `facets:` mapping block,
which
serving then indexes deterministically as the no-model recall floor. It runs only when BOTH
`TYPESAFE_API_KEY` and `FACET_TAXONOMY_PATH` are set (and only for a model id with a declared
calibration posture; without one it stamps nothing and says so), is idempotent (a card with a
`facets` block is
skipped) and fail-closed (a dimension the model cannot settle confidently is left unlabelled,
never
guessed), so a corpus that never runs it is unchanged and serves exactly as before. See the
[semantic layer](../reference/hive-serve.md#semantic-layer-optional-off-by-default) it feeds.

**The isolation eval is the deploy gate.** Before deploy, the eval harness over a product's
question set must show **zero cross-product bleed**, plus no regime or version regression. No
product ships without it.

Module-level detail: [hive-gen reference](../reference/hive-gen.md).

## The layers on top

Four mechanisms sit above the base concept corpus. Each solves a problem concept cards alone cannot.

### Corrections: fixing a card without editing it

A card can be **wrong or stale** without anyone wanting to edit the distilled prose, which is a
reviewed artifact whose value is partly that it records what the source said.

A correction is an ordinary card at `concepts/<product>/corrections/<slug>.md` with
`type: correction` and `corrects: <path-id>`.

- **Surface, do not resolve.** The resolver reverse-looks-up the **active** corrections of every
  selected concept and **co-pulls** them into the bundle *after* the concept's own traversal,
  deliberately **unbudgeted**, because a correction must never be dropped or the wrong fact stands.
  The answer prompt treats it as authoritative.
- **Never selected, never listed.** Corrections are excluded from the selectable index and from
  index listings. They only ride along with their target.
- **Supersede, do not delete.** A newer correction can `supersedes:` older ones, flipping them to
  `status: superseded`, kept in git for history. More than one active correction on a concept is a
  **lint warning for a human**, never an auto-merge.

### Memory: what a practitioner learned

Concepts and corrections describe **how the product works**. Memory captures **what someone
learned**, especially client-specific operational knowledge. It lives in two tiers:

- **Personal, private, in the ledger.** Jotted with `remember`, recalled with `recall`
  (deterministic filtering, no model at serve time), removed with `forget`. Never enters git, never
  visible to another owner.
- **Global, shared, client-scoped, in git.** A promoted memory is a `type: memory` card at
  `clients/<client>/memory/<slug>.md`. **Selectable**, unlike a correction, within client context.

**The invariant:** memory is client-specific and lives in a `clients/<client>/` namespace, so it
**structurally cannot touch `concepts/`**. A lesson belonging in core knowledge is a correction or
a new concept, never a memory. Core documentation cannot be polluted by client specifics.

For selection and traversal, see [the resolver's client-scope rules](../reference/hive-serve.md#the-resolver).
These are retrieval controls, not authorization; see [the serving trust boundary](../guides/serving-cards.md#identity-and-what-it-is-not).

### The write path, and why the read door holds no forge credential

`hive-serve` is **keyless by default and never writes a card**. Its only writes are each person's
own ledger rows, and its `retrieval` tool profile makes none. Contributions go to a separate
service: an assistant files a draft through the
[**Hive App connector**](../reference/hive-app.md#file-notes-through-an-assistant), reviewers
approve or decline it, and only an approved card is
[published](../reference/hive-app.md#publish-reviewed-cards).

> **Deprecated.** `hive-author` (`vf-hive-author`), which files contributions as issues on the
> corpus repository, is deprecated and planned for removal in a later release. The Hive App
> connector is the only supported write route. See
> [the deprecation notice](../reference/hive-author.md).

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
    accTitle: The write path
    accDescr: An agent files a draft through the Hive App connector. Reviewers approve it, the approved card is published to the corpus, and the next corpus sync picks it up.
    agent(["Agent"]) --> app["Hive App<br/>connector"] --> review{{"Reviewers<br/>approve"}}
    review --> publish["Publication"]
    publish ==>|into the corpus| sync["Next corpus sync"]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class agent actor
    class review gate
    class app boundary
```

The connector files a new card with `submit_card`. It also keeps two older, hard-separated tool
names: `submit_memory_promotion` (requires a client) and `submit_correction` (targets a core
concept id).

**Conflict is a two-layer gate.** When a promoted memory would collide with another for the same
client on the same subject, a deterministic lint enumerates candidate pairs and an LLM judge scores
each. A genuine conflict **blocks the PR** until a human resolves it. The scorer is **fail-safe:
any model error scores as a conflict and blocks.**

### The database-object tier

Concept cards describe **how a product works**. They do not describe **the data model**: tables,
columns, types, keys, stored procedures.

**This is a different mechanism from stages 1 and 2.** Concept cards are *distilled by a model*
from messy prose, which involves judgment and paraphrase. Schema is exact and must stay exact, so
this tier is produced by a **deterministic parser with no model in the loop**, and its output is
verbatim. The engine for DDL is **sqlglot**: a real dialect-aware tokenizer and AST, never regex.
A MySQL catalog workbook takes
[a separate path](../reference/hive-dbparse.md#mysql-information_schemacolumns-imports).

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
    accTitle: Database objects to cards, with no model
    accDescr: parse_tables, parse_aux and parse_plsql read deploy DDL per dialect with sqlglot. reconcile unions dialects by object name. emit writes one card per object plus a manifest and logs. A hard gate fails the run if anything was unparsed or the card count differs from the parsed objects.
    ddl[("deploy DDL<br/>per dialect, per module")]
    ddl --> pt["parse_tables<br/><i>CREATE TABLE to columns, types, PK</i>"]
    pt --> aux["parse_aux<br/><i>COMMENT ON · FK · INDEX · SEQUENCE</i>"]
    aux --> pl["parse_plsql<br/><i>package/proc/func/trigger/view<br/>signature + verbatim body</i>"]
    pl --> rec["reconcile<br/><i>dialect against dialect by name; type deltas;<br/>merge package spec+body</i>"]
    rec --> emit["emit<br/><i>one card per object, plus manifest and logs</i>"]
    emit --> gate{"Hard gate<br/>unparsed means fail<br/>cards == parsed objects"}
    gate -->|pass| out[("concepts/&lt;product&gt;/db/{tables,plsql}/*.md<br/>+ manifest.jsonl + conflicts.log")]
    gate -->|fail| failed["nonzero exit<br/><i>generated files remain</i>"]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class ddl,out store
```

- **`parse_tables`** turns each `CREATE TABLE` into columns, primary key and inline constraints,
  degrading gracefully via a token-level fallback where the parser bails on storage clauses.
- **`parse_aux`** overlays out-of-line facts: `COMMENT ON` kept **verbatim** as the human
  description, foreign keys, indexes, sequences.
- **`parse_plsql`** captures every programmatic unit with its signature and **full body copied
  verbatim**. Unit boundaries come from the tokenizer, not line heuristics: a `/` terminates a unit
  only when it stands alone on its line, so a division inside a body cannot truncate it.
- **`reconcile`** matches definitions of the same object across dialects, records per-column and
  per-body deltas, and merges a package spec with its body.

For gate requirements, failed-output handling and duplicate rules, see the
[hive-dbparse reference](../reference/hive-dbparse.md#the-verification-gate).

**Served on demand, kept out of the concept index.** This tier can be many times the size of the
concept corpus and is schema-level rather than narrative, so putting it in `list_concepts` would
drown concept retrieval. Db cards are reached **only** through `find_db_objects`.

### Exact source records and API specifications

Concept cards summarise how a system works; they are not meant to duplicate every table row, field
mapping, diagram or API operation. Two mechanisms keep exact values alongside cards:

- **Source records (`hive-ingest`).** Document, mapping, table and diagram records copied into
  `RECORDS_DIR` (shared) or `CLIENTS_DIR` (client-scoped) are searched and read verbatim by
  `hive-serve`'s `find_records` and `get_record` tools with no model involved. Cards cite exact
  elements by record id (such as `widget/doc/bench-guide@v1.2#t4.r9`), and
  [`hivegen-citation-lint`](../reference/hive-gen.md#the-citation-lint) verifies every citation and
  flags when a newer version of the source record changed it.
- **API specifications (`hive-apispec`).** OpenAPI 3, JSON Schema, XSD, WSDL and Postman
  collections/environments become `dbobject` cards deterministically with secret redaction and an
  independent round-trip check. They are reached through `find_db_objects` or by card id; see
  [hive-apispec](../reference/hive-apispec.md#where-to-put-the-records).

### The issue-journal tier

> **Deprecated importer.** See the [`hive-zendesk` deprecation and replacement
> workflow](../reference/hive-zendesk.md).

Neither concepts nor memory record **what has actually gone wrong at a site**. The issue journal
adds one thin `type: issue` card per closed support ticket under `clients/<client>/issues/`.

**A journal entry is deliberately not a knowledge card.** Distilling each ticket into an
explanation would restate the concept corpus thousands of times and dilute retrieval. An entry
carries what happened, how it closed, and links to the concepts that explain the behaviour. Its
purpose is *awareness*. The skills state the contract explicitly: **an entry is a lead, never a
root cause.**

Two properties follow:

- **Client-scoped, like memory.** One client's incidents never reach another's answer.
- **Linking is a separate stage from distillation.** The distiller has never seen the corpus, so
  any card id it invents resolves rarely. Cards are emitted with `related: []` and linked
  afterwards against real ids by a model shown a shortlist and free to decline.

## Stage 3: serving

**Goal:** serve cards to people and tools, and track each person's *work*, without reintroducing a
heavy retrieval stack.

**Package:** `tooling/hive-serve` (module `hiveserve`, CLI `hiveserve`).

### One core, two doors, two stores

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
    accTitle: One core, two doors, two stores
    accDescr: The resolver reads cards from git, the database-object and records modules read database-object manifests and records from git, and the ledger module reads and writes Postgres. The REST door reaches only the resolver and serves schedulers, scripts and HTTP tools; the MCP door reaches all three groups and serves an MCP client.
    subgraph stores["Stores"]
        git[("git: concepts/ · clients/ · sources/<br/>knowledge · read-only, versioned")]
        db[("Postgres: LEDGER_DSN<br/>work state · mutable, per-owner")]
    end
    subgraph core["hiveserve core"]
        resolver["resolver.py<br/>cards by id"]
        aux["dbobjects.py · records.py<br/>db search, records"]
        ledgerc["ledger.py<br/>objectives + entries + memory"]
    end
    subgraph doors["Two doors"]
        rest["REST door · app.py<br/>FastAPI, OpenAPI"]
        mcp["MCP door · mcp_app.py<br/>18 tools"]
    end
    git --- resolver
    git --- aux
    db --- ledgerc
    resolver --- rest & mcp
    aux --- mcp
    ledgerc --- mcp
    rest --> callers(["schedulers · scripts · HTTP tools"])
    mcp --> agent(["MCP client<br/>streamable-HTTP or stdio"])
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class git,db store
    class callers,agent actor
```

Two transports, one codebase: `serve --stdio` runs MCP over stdio; `serve --http` serves the REST
routes **and** a mounted MCP streamable-HTTP app from one FastAPI process.

**Door 1, REST.** Read-only. Auto-generated OpenAPI at `/docs`.

| Method | Path | Returns |
|---|---|---|
| `GET` | `/healthz` | liveness. **Does not check the corpus** |
| `GET` | `/metrics` | Prometheus exposition |
| `GET` | `/concepts` | the lean index: ids, titles, products, types |
| `GET` | `/find_concepts` | lean metadata hits from search over metadata and cached body words |
| `GET` | `/card/{card_id}` | one card as JSON `{"id", "markdown"}` |
| `POST` | `/resolve` | a bundle of cards, neighbours, **and any active corrections** |

**Door 2, MCP.** **18 tools and no prompts**, or the 8 retrieval tools alone under the `retrieval`
[tool profile](../reference/hive-serve.md#tool-profiles). Behaviour lives in skills that travel with the
client, not in the connector: a connector should offer *capabilities*, while *when to investigate
versus plan versus teach* belongs with the agent.

| Group | Tools |
|---|---|
| Retrieval | `list_concepts`, `find_concepts`, `get_card`, `resolve` |
| Database objects | `find_db_objects` |
| Records | `find_records`, `get_record` |
| Visual assets | `get_asset` |
| Work ledger | `start_objective`, `list_objectives`, `get_objective`, `append_entry`, `set_status`, `record_quiz_result` |
| Personal memory | `remember`, `recall`, `forget`, `promote` |

`find_db_objects` is **LLM-free**, in the same family as `recall`. It runs keyword matching over
each product's `db/manifest.jsonl`, filterable by kind or module. Find an object by name or by its
verbatim `COMMENT ON` text, then read the exact schema.

### Two-tier card-to-record and visual-asset serving

`hive-serve` keeps cards small and fast to scan while giving assistants direct access to exact
source detail and images on demand:

- **Exact-identifier recall (`find_concepts`):** `find_concepts` combines BM25F field scoring with
  `hivegen.exact_index.ExactIdentifierIndex`. When `RECORDS_DIR` (or client records under
  `CLIENTS_DIR`) is set, technical identifiers from each card's newest cited records propagate onto
  the card under strict client isolation. Querying an exact parameter, table, hook, or endpoint
  ranks the owning card directly.
- **Card-to-record bridge (`get_card` notice + `get_record` + card-scoped `find_records`):**
  `get_card` stays strictly text-only. It appends a bounded `Available source records` notice (at
  most 2,500 bytes and 12 records) showing size, table count, top sections, and technical anchors.
  When `ASSETS_DIR` is set, it also appends an `Available visual assets` notice. `get_record`
  returns whole documents up to 16 KB inline in one call (`mode="auto"`). It also fetches multiple
  sections and tables (`sections=["sec-a", "t1"]`) and renders compact Markdown pipe tables or
  key-value bullets preserving row anchor IDs. `find_records(query, card_id=...)` scopes
  exact-identifier and full table key-value search to the records cited by one card, with
  TTL-debounced `stat()` caching and strict client isolation.
- **On-demand visual assets (`get_asset`):** Raw image binaries live outside git under `ASSETS_DIR`.
  `get_asset` returns JSON metadata plus native MCP `ImageContent` (PNG, JPEG, WebP, or GIF up to
  3.75 MiB). It enforces fail-closed `held-back.txt` deny lists, magic-byte MIME verification, and
  strict client scope isolation.

> **`/healthz` does not check the corpus.** A service with a stale or empty mount answers
> `{"ok":true}` while serving nothing. Alert on the card-count gauge; see
> [metrics](../reference/metrics.md).

### The skills

The behaviour that used to live as connector prompts now ships as **skills** in `skills/`,
installed through a plugin. A skill is auto-selected from the user's intent and carries the
standing rules: ground every claim in a card's `sources:`, respect isolation, track work in the
ledger.

| Skill | Auto-engages on | What it does |
|---|---|---|
| `hive` (base) | any product question | grounds every answer in cards and records, cites sources, reaches for tools proactively, honours isolation |
| `diagnose-an-issue` | a live ticket, "why did X fail" | client cards **first**, then baseline product cards, then prior issues; separates client-modified from vanilla behaviour |
| `plan-an-implementation` | "help me set up / redesign X" | grounds a change in concept and client cards; offers a test-plan or spec artifact |
| `learn-a-topic` | *only* an explicit "teach me X" | a tracked, quiz-based curriculum that **resumes** across sessions via the ledger; untracked on a `retrieval` connector |
| `contribute` | "this card is wrong", "remember this" | interviews, drafts a card, then files through the Hive App connector after confirmation |
| `review` | reviewing waiting cards | lists tasks, opens one card at a time, and records reviewer decisions through the Hive App connector only on the reviewer's word |

A one-off "explain X" stays on the base skill. No learning plan.

### The work ledger

One Postgres database, named by `LEDGER_DSN`. It holds **per-owner state**, never canonical
knowledge, and it is not a file in git. See
[the ledger](../reference/hive-serve.md#the-ledger) for the storage contract and why it is not a
file.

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
erDiagram
    accTitle: An objective and its log
    accDescr: An objective, owned by an authenticated identity, has a log of entries; each entry is grounded in card ids.
    OBJECTIVE ||--o{ ENTRY : "has a log of"
    OBJECTIVE {
        text   id PK
        text   owner        "authenticated identity · never client-supplied"
        text   mode         "investigate | implement | learn"
        text   goal
        text   status       "open | active | resolved | done"
        json   external_ref "nullable · seam for ticket linkage"
        text   visibility   "private"
        text   created_at
        text   updated_at
    }
    ENTRY {
        text   id PK
        text   objective_id FK
        text   kind         "plan | step | finding | decision | quiz_result | note"
        text   content
        json   card_ids     "the cards this entry was grounded in"
        text   created_at
    }
```

The third table, memory, is owned the same way and joins neither of the other two:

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
erDiagram
    accTitle: A memory
    accDescr: A memory is owned by an authenticated identity, optionally tagged with a client, cites card ids, and its visibility records whether promotion was requested.
    MEMORY {
        text   id PK
        text   owner        "authenticated identity · never client-supplied"
        text   text         "the remembered fact"
        text   client       "optional tag; required to promote"
        json   tags
        json   card_ids
        json   external_ref
        text   visibility   "private | promotion_requested"
        text   created_at
        text   updated_at
    }
```

**Identity and owner-scoping.** The app is auth-agnostic. It reads the caller's identity from a
**trusted header injected by the gate** and keys every row on it as `owner`; for stdio it falls
back to a configured default. `owner` is **always** derived server-side, **never a tool
parameter**, so one person can never read or write another's objectives or memory.

### A session in motion

The **diagnose** skill sets the behaviour, the agent is the loop, and the layer retrieves and records:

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
sequenceDiagram
    accTitle: One diagnosis, end to end
    accDescr: A consultant's question starts an objective in the ledger. The agent finds and resolves cards, records grounded findings as entries, answers citing sources, and later closes the objective with a decision. The next session rehydrates the whole trail from the objective id.
    actor U as Consultant
    participant C as Agent
    participant M as hive-serve (MCP door)
    participant G as git cards
    participant L as Postgres ledger

    U->>C: "waves running slow<br/>at <client>"<br/>(diagnose engages)
    C->>M: start_objective(<br/>mode=investigate,<br/>goal=…)
    M->>L: INSERT objective<br/>(owner from<br/>the gate header)
    C->>M: find_concepts(<br/>"wave replenishment")<br/>then resolve(depth=1)
    M->>G: read cards<br/>+ neighbours<br/>+ active corrections
    G-->>C: card bundle<br/>(with sources:)
    C->>M: append_entry(<br/>kind=finding,<br/>grounded in those card ids)
    M->>L: INSERT entry
    C-->>U: grounded hypothesis,<br/>cites sources
    U->>C: (later) "it was replen lagging"
    C->>M: set_status(resolved)<br/>+ append_entry(<br/>decision)
    M->>L: UPDATE + INSERT
    Note over C,L: Next session, get_objective(id)<br/>rehydrates the whole trail.
```

Module-level detail: [hive-serve reference](../reference/hive-serve.md).

## The two stores

A simple way to hold the whole system in mind:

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
    accTitle: Knowledge in git, state in Postgres
    accDescr: Knowledge is read-only at serve time, versioned and curated through pull requests. Per-owner state is mutable, named by LEDGER_DSN, and cites cards by id without storing them.
    subgraph K["Knowledge · git"]
        direction TB
        k1["concepts/ · corrections/ · clients/…/memory/"]
        k2["read-only at serve time"]
        k3["versioned · curated via PR"]
        k4["portable, zero-infra"]
    end
    subgraph W["Per-owner state · Postgres"]
        direction TB
        w1["named by LEDGER_DSN"]
        w2["mutable, per-owner"]
        w3["objectives + entries + memory"]
        w4["cites cards, never stores them"]
    end
    k1 ~~~ k3
    k2 ~~~ k4
    w1 ~~~ w3
    w2 ~~~ w4
    K -. "entries and memory reference card ids" .-> W
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
```

Knowledge is *what is true*. Per-owner state is *what a person is doing and privately knows*. They
touch only through **citations**: an entry records the `card_ids` it relates to.

Blow away the ledger and you lose work history and private notes, not knowledge. The git cards are
untouched.

The one bridge from private to shared is **promotion**: a sanitised, human-approved personal note
becomes a client-scoped memory card in git.

## End to end, one thread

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
    accTitle: End to end, one thread
    accDescr: One raw spec becomes a checked, secret-masked document record through hive-ingest, and placement proposes the card it updates. An assistant files the draft through the Hive App connector, reviewers approve it, and hive-serve resolves the card and exact record element for a question, logging an objective in the ledger.
    d["Replenishment_Spec.pdf<br/>raw source file"]
    d -->|"hive-ingest: scan, extract, place"| r[("example/doc/replenishment@v1.0<br/>checked, masked record")]
    r -->|"assistant + Hive App review"| c[("concepts/example/replenishment-logic.md<br/>card citing record id")]
    c -->|"hive-serve: resolve + get_record"| q(["'how does replenishment trigger?'"])
    q -->|diagnose skill| ans["Grounded answer citing card and record<br/>plus an objective in the ledger"]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class r,c store
    class q actor
```

1. **Ingest.** `hive-ingest` scans the folder into a file ledger, runs credential checks, converts
   the PDF with Docling, masks secrets, removes bloat with a removal list, and places each element
   against the corpus.
2. **Draft and review.** The assistant drafts or updates a card citing the record id (verified by
   `hivegen-citation-lint`) and files it through the Hive App connector; reviewers approve and
   publish it to git alongside the copied record. (On the legacy scripted route, `hive-prep` and
   `hive-gen`'s deprecated model stages ran offline instead.)
3. **Serve.** A consultant asks the agent. The skill engages, calls `resolve` for the concept card,
   its neighbours and any active corrections, calls `get_record` if an exact table row or value is
   needed, and answers **citing the card's `sources:` and record ids**. Findings are logged to the
   ledger, so the investigation resumes later.

No vector database, no re-embedding, no external index. Git files and an agent, with a thin
relational memory beside them.

## See also

- [Architecture](architecture.md), the short version
- [Cards](cards.md), the OKF format in detail
- [Principles](principles.md), the decisions that constrain everything
- [Building a corpus](../guides/building-a-corpus.md), the operator's path through ingest and corpus builds
