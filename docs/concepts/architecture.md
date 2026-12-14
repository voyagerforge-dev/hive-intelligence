# Architecture

Local ingest tools and deterministic parsers produce exact source records and placement proposals.
The Hive App connector reviews and publishes cards. One service serves both cards and records. Two
stores keep knowledge and work state apart.

This is the shape of the system in one page. For the long form, with every gate and the layers on
top, read [the pipeline end to end](pipeline.md).

On the active route, `hive-ingest` and optional self-hosted [`hive-reader`](../reference/hive-reader.md)
turn raw files into checked, secret-masked records and placement proposals with no LLM before card
writing. An assistant writes card drafts and corrections through the Hive App connector. Reviewers
approve them before publication into git. `hive-serve` then reads cards, source records, and
optional external visual assets to an agent. The older scripted pipeline (`hive-prep` deprecated,
feeding `hive-gen`'s [deprecated model stages](../reference/hive-gen.md#deprecated-model-stages))
remains documented below for existing consumers:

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
    accTitle: Active ingest, local reading, review, and two-tier serving architecture
    accDescr: Raw files pass through hive-ingest and optional local hive-reader into exact records and placement proposals. An assistant drafts cards and corrections through the Hive App connector; reviewers approve them before publication into the corpus in git. hive-serve reads cards, records, and optional external visual assets over REST and MCP to an agent.
    raw["Raw source files"]
    ingest["hive-ingest<br/>ledger · SimHash · credential checks ·<br/>records · placement · splits"]
    reader["hive-reader · optional<br/>local Docling · CLIP · PaddleOCR-VL"]
    records[("Exact records<br/>docs · sheets · diagrams")]
    agent(["An assistant or agent"])
    app["Hive App connector<br/>drafts, corrections, memory<br/>filed for review"]
    review{{"Reviewers approve<br/>before publication"}}
    corpus[("Corpus, in git<br/>concepts/ · clients/ · sources/")]
    assets[("External assets<br/>ASSETS_DIR · outside git")]
    serve["hive-serve<br/>REST door · MCP door"]
    raw --> ingest --> records
    ingest <-->|reader URL| reader
    records -.->|copied in| corpus
    records -.->|placement proposals| agent
    agent --> app --> review
    review ==>|published| corpus
    corpus --> serve
    assets -.->|get_asset| serve
    serve <--> agent
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class records,corpus,assets store
    class agent actor
    class app boundary
    class review gate
```

## Assistant ingest, local reading, and the LLM boundary

**`hive-ingest`** runs beside the source files over local MCP or CLI. Rather than feeding raw files
to an LLM before extraction, it separates **deterministic accounting and local reading** from
**card writing**:

- **No LLM before card writing.** Pass `--reader-url` to use self-hosted
  [`hive-reader`](../reference/hive-reader.md). Local Docling, CLIP picture triage, PP-DocLayoutV3,
  and PaddleOCR-VL-1.6 table and screenshot `Spotting:` replace pre-writing LLM calls. Unsure
  handler and sheet questions go to the person queue, and unsure boilerplate stays kept
  (`bloat-safe-keep`). Unsure placements defer straight to `pending_changes`, so the card writer
  picks the target and writes the card in one pass.
- **Seed runs and grow runs.** A **seed run** builds the initial cards and published decision
  record (`decisions.jsonl`) for a corpus or subject. A **grow run** compiles earlier published
  decisions with `hiveingest build-reference` and passes `--reference` to `diagrams`, `decide`, and
  `place`. Earlier answers are reused under strict authority order (`person > claude > jev > code`)
  with correction cancellation and non-destructive fuzzy-match guards.
- **Folder scan, near-duplicate scan, and file ledger.** Every file gets one ledger entry with
  content-based format detection, version-family grouping, and optional routing pins. `scan` also
  flags near-duplicates using 64-bit SimHash and exact Jaccard similarity. A ledger gate refuses
  the run if the folder and ledger disagree.
- **Credential checks and secret masking.** Credential files - and ZIP archives or Office packages
  containing one - are excluded before any handler sees them. Secrets inside text, tables, and
  excerpts are masked as `[masked]` before records or model prompts are written.
- **Calibrated Jev safety.** `decide` and `place` require an exact calibrated Jev model id
  (default `jev-1.13.0`) with per-kind confidence floors and `alone` allowlists. Boilerplate is
  keep-only and transcribed-text review never settles `wrong` alone. Candidate versions must pass
  `hiveingest replay-calibrate`.
- **Structured records and PDF cleaning.** Docling builds document records, keeps DOCX tracked
  changes as CriticMarkup, and removes bloat with a restorable removal list. Browser-PDF exports
  also clean code gutters and spaced technical identifiers. Pinned `.json` files extract without
  Docling. Native readers build spreadsheet mapping and table records. Diagram extraction reads
  VSDX/PPTX shapes, metafiles, local table grids, local screenshots, and labels-only flat diagrams.
  `hive-apispec` turns API specifications into `dbobject` cards, and `hive-ingest` routes
  unencrypted MySQL `information_schema.COLUMNS` `.xlsx` workbooks directly to `dbobject`.
- **Gap map, placement completeness, split planning, and typed links.** `gaps` shows what a corpus
  lacks. `place` proposes targets and reports `unplaced_documents` and `placement_complete` so
  partial placement never passes silently. When a concept card exceeds 6 substantive source
  documents, `plan-splits` generates deterministic zero-ML TF-IDF Ward hub-and-child split plans
  (zero embeddings persisted). `build-links` proposes deterministic 7-kind typed links (`links:`),
  writing only with `--apply`. `hive-ingest` writes no concept-card prose; assistants draft cards
  through the [Hive App connector](../reference/hive-app.md#file-notes-through-an-assistant).

See [hive-ingest](../reference/hive-ingest.md) and [hive-reader](../reference/hive-reader.md).

## Scripted preparation and legacy card creation

### Stage 1: scripted preparation (`hive-prep`, deprecated)

> **Deprecated.** `hive-prep` is deprecated and planned for removal in a later release; new setups
> should use [`hive-ingest`](../reference/hive-ingest.md#use-it-from-an-assistant). It remains
> published for existing scripted pipelines. `hive-ingest` does not yet extract legacy `.doc`, `.xls` and `.ppt` files and replaces no
> `hive-prep` command in a scripted run without an assistant session. See
> [what still uses hive-prep](../reference/hive-prep.md#what-still-uses-hive-prep).

It takes a directory of raw documents and produces **atomic markdown**: one clean, single-topic
file per source, with metadata frontmatter. The governing idea is *put the intelligence up front in
one reviewable file, then let deterministic code do the rest*. Commands run in sequence: `scan`,
`dups`, `validate-plan`, `dedup-formats`, `normalize`, `route`, `transform`, `stamp`,
`validate-atomic`. See [hive-prep](../reference/hive-prep.md).

### Stage 2: card creation (`hive-gen`)

> **Model stages deprecated.** Taxonomy, assignment and distillation below are deprecated and
> planned for removal in a later release; they remain for existing consumers. New ingest uses
> [`hive-ingest`](../reference/hive-ingest.md#use-it-from-an-assistant) and publishes through the
> [Hive App connector](../reference/hive-app.md#file-notes-through-an-assistant). The card model,
> `promote()`, post-promote passes (facets, conformance, index) and `hivegen-citation-lint` are
> not deprecated. See [what is deprecated and what stays](../reference/hive-gen.md#deprecated-model-stages).

**`hive-gen`** historically turned atomic markdown into cards in two deprecated model passes with a
human gate after each:

- **Taxonomy *(deprecated)*.** Given the documents for one functional area, the model proposes a
  list of concepts to `taxonomy.<area>.draft.yaml` and stops for a person to edit into
  `taxonomy.<area>.yaml`.
- **Assignment and distillation *(deprecated)*.** The model assigns documents to approved concepts
  and writes draft cards into `drafts/` with `status: draft` for human review.
- **Promotion and post-promote *(active)*.** `promote()` moves approved drafts into
  `concepts/<product>/`. Post-promote commands (`hivegen-conformance-pass`,
  `hivegen-index-generate`, `hivegen-citation-lint`, and optional `hivegen-facet-pass`) normalise
  cards, verify record citations and regenerate the index.

## Serving (`hive-serve`)

**`hive-serve`** is one core with two doors and two stores.

The read path, module by module. Both doors call the same transport-agnostic wrappers; only the MCP
door reaches the database-object tier, the record store and the ledger:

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
    accTitle: The read path, module by module
    accDescr: Both doors call the same transport-agnostic wrappers in tools.py, which use resolver.py and ranking.py over the read-only card tree. Only the MCP door reaches the database-object tier, records.py over the record tree, and the ledger.
    agent(["An agent client"])
    subgraph doors["Two doors"]
        direction LR
        rest["REST · app.py<br/>shared cards only"]
        mcp["MCP · mcp_app.py<br/>18 tools · client context · ledger"]
    end
    subgraph core["One core"]
        direction LR
        tools["tools.py<br/>transport-agnostic wrappers"]
        aux["dbobjects.py · records.py<br/>db manifests · exact records"]
        ledgerm["ledger.py<br/>owner-scoped rows"]
        resolver["resolver.py<br/>load_index · get_card · resolve"]
        ranking["ranking.py<br/>keyword scorer, no embeddings"]
    end
    cards[("concepts/ · clients/ · sources/<br/>files in git, read-only")]
    db[("Postgres<br/>objective · entry · memory")]
    agent --> rest
    agent --> mcp
    rest --> resolver
    rest --> tools
    mcp --> tools
    mcp --> aux
    mcp --> ledgerm
    tools --> resolver
    tools --> ranking
    resolver --> cards
    aux --> cards
    ledgerm --> db
    aux ~~~ resolver
    ranking ~~~ db
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class agent actor
    class cards,db store
```

### One core and two-tier serving

Both doors share retrieval wrappers and the resolver, while exposing different client-context
surfaces. See [the resolver reference](../reference/hive-serve.md#the-resolver) for scope and
[the serving trust boundary](../guides/serving-cards.md#identity-and-what-it-is-not) for access.

`hive-serve` bridges compact curated cards to full verbatim evidence in two tiers without bloating
card bundles:

- **Tier 1 (cards and exact-identifier recall):** `find_concepts` ranks cards with BM25F plus
  `hivegen.exact_index.ExactIdentifierIndex`. It also propagates technical identifiers from each
  card's newest cited source records under strict client isolation. `resolve` follows typed
  `links:` and `related:` edges (query-ranked when `query` is given, excluding link `source` quotes
  from `max_chars`) and attaches approved corrections. `get_card` stays strictly text-only. It
  appends a bounded `Available source records` notice (at most 2,500 bytes and 12 records) with
  size, table count, top sections, and technical anchors. When `ASSETS_DIR` is set, it also appends
  `Available visual assets` with verified asset ids.
- **Tier 2 (on-demand exact records and visual assets):** `get_record` returns whole documents up
  to 16 KB inline in one call (`mode="auto"`). It also fetches multiple sections or tables
  (`sections=[...]`) and renders compact Markdown or key-value tables with row anchor IDs.
  `find_records(query, card_id=...)` scopes record search to the source records cited by one card,
  indexing full table key-value rows with TTL-debounced `stat()` caching. `get_asset` serves
  verified raster images (up to 3.75 MiB) on demand from external `ASSETS_DIR` outside git. It
  enforces fail-closed `held-back.txt` deny lists, magic-byte MIME checks, and strict client
  isolation.

### Two doors

**REST**, for anything that speaks HTTP:

| Route | Purpose |
|---|---|
| `GET /healthz` | liveness. See the warning below |
| `GET /metrics` | Prometheus exposition |
| `GET /concepts` | the lean index (optional `?product=` filter) |
| `GET /find_concepts` | search metadata and cached body words; return lean metadata hits |
| `GET /card/{card_id}` | one card as JSON `{"id", "markdown"}` |
| `POST /resolve` | several cards plus their corrections, as one bundle |

**MCP**, for any client that speaks it, exposing eighteen tools in three groups: retrieval (`list_concepts`,
`find_concepts`, `get_card`, `resolve`, `find_db_objects`, `find_records`, `get_record`, `get_asset`), work state (`start_objective`,
`list_objectives`, `get_objective`, `append_entry`, `set_status`, `record_quiz_result`), and
personal memory (`remember`, `recall`, `forget`, `promote`). Seven of them write the caller's
ledger rows, and each declares to clients whether it is read-only, an additive write or a
destructive one. That is the default `full` tool profile; the `retrieval` profile exposes the
retrieval group alone and opens no ledger, for a connector that must not write. See
[tool profiles](../reference/hive-serve.md#tool-profiles).

> **`/healthz` does not check the corpus.** It reports that the process is up. A service with a
> stale or empty mount answers `{"ok":true}` while serving nothing. Alert on the card-count gauge
> instead; see [metrics](../reference/metrics.md).

### Two stores

| | Knowledge | Work state |
|---|---|---|
| What | cards and [records](../reference/hive-serve.md#records) | objectives, entries, personal memory |
| Where | markdown, YAML and JSONL in git | Postgres |
| Lifecycle | reviewed, versioned, shared (or client-scoped) | mutable, per-person, private |
| Written by | curation through review, and deterministic/checked ingest | the agent, during use |

They are never mixed. Knowledge is the thing many people rely on being true, so it goes through
review and lives in version control. Work state is one person's in-progress thinking, so it is
mutable and needs no ceremony.

Keeping them apart is what lets the corpus be trustworthy without making it annoying to use. It is
also why promoting a personal memory into shared knowledge is an explicit act that ends in a
draft for review, rather than a database write.

## No model at serving time

**By default `hive-serve` makes no model calls.**

Consequences worth naming, all true of the default keyless mode:

- **Cheap.** Serving is file reads and, for work state, one database query.
- **Deterministic.** The same request returns the same cards, every time.
- **Auditable.** What the agent saw is exactly what is in git at that commit.
- **Portable.** No gateway, no keys, no vendor.

The reasoning is the agent's job. Hive's job is deciding what the agent is allowed to reason over,
and that decision was made by a person, earlier, on the record.

An **optional, key-gated semantic layer** can additionally consult a System One typed-judgment
model to rank retrieval candidates as a corpus grows (Hive supports the TypeSafe System One API
and is validated with TypeSafe's Jev; the model id is passed through opaquely). It is off unless a
key is configured, keeps recall in
deterministic code, never egresses client-sensitive text, and fails open to the path above - so the
keyless, portable mode described here is always available, and a model without a declared
calibration posture never influences decisions. When it is on, the consequences above change
accordingly (it is no longer keyless or vendor-free). See
[the semantic layer](../reference/hive-serve.md#semantic-layer-optional-off-by-default).

If you want semantic *search* as well, the corpus is plain markdown: embed the cards into your own
index and run both paths against the same content. See
[alongside an existing RAG system](../guides/alongside-rag.md).

## The write path

`hive-serve` holds no credential that can change the corpus, which is deliberate: the read path is
the part exposed to the widest audience, so nothing taken from it can rewrite what everyone reads.
It is not empty-handed. Under the default `full` tool profile it holds `LEDGER_DSN`, and with it
every person's work ledger and private memory; a connector that needs neither runs the `retrieval`
profile, which opens no ledger at all.

When someone wants to correct a card or promote a memory, their assistant files a draft through
the [**Hive App connector**](../reference/hive-app.md#file-notes-through-an-assistant), a separate
service. Reviewers approve or decline it, and only an approved card is
[published](../reference/hive-app.md#publish-reviewed-cards) to the corpus.

> **Deprecated.** `hive-author` (`vf-hive-author`), which files corrections and memory as issues
> on the corpus repository, is deprecated and planned for removal in a later release. The Hive App
> connector is the only supported write route. See
> [the deprecation notice](../reference/hive-author.md).

The chain of custody:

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
    accTitle: The chain of custody
    accDescr: hive-serve holds no forge credential and writes no card. An agent files a draft through the Hive App connector, including a memory that hive-serve's promote prepared. Reviewers approve or decline it. An approved card is published as a pull request on the corpus repository or into an outbox, and the corpus changes only after that.
    agent(["An agent, or the person using one"])
    serve["hive-serve<br/><b>no forge credential</b><br/>proposes, writes no card"]
    app["Hive App connector<br/>files a draft for review"]
    review{{"Reviewers approve<br/>or decline it"}}
    publish["Publication<br/>pull request or outbox"]
    corpus[("concepts/ · clients/<br/>the corpus, in git")]
    agent --> serve
    serve -.->|"promote prepares a submission,<br/>the agent drafts it"| app
    agent -->|submit_card| app
    app --> review
    review -->|approved| publish
    publish ==>|"after the corpus<br/>accepts it"| corpus
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class agent actor
    class review gate
    class app boundary
    class corpus store
```

## Extensions

**`hive-dbparse`** turns Oracle/DB2 DDL trees and MySQL `information_schema.COLUMNS` `.xlsx`
workbooks (`--info-schema`) into `dbobject` cards deterministically, with no model. See
[the verification gate](../reference/hive-dbparse.md#the-verification-gate) and
[MySQL imports](../reference/hive-dbparse.md#mysql-information_schemacolumns-imports).

**`hive-apispec`** turns API specifications into `dbobject` cards deterministically, with no
model. See [its gate](../reference/hive-apispec.md#the-gate).

**`hive-zendesk`** *(deprecated)* distils closed support tickets into client-scoped `issue`
cards. See the [deprecation and replacement workflow](../reference/hive-zendesk.md).
