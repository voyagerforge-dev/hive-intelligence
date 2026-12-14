# Using Hive alongside an existing RAG system

Hive is usually described as an alternative to **retrieval-augmented generation (RAG)**. It is also
useful as a stage *in front of* one, and that is often the cheaper way to adopt it.

If you already run a RAG system that underperforms, you do not have to replace it. Most of the time
the problem is not the part you would replace.

## The failure that is usually misdiagnosed

When a RAG system gives bad answers, the reflex is to improve ranking: add a reranker, tune the
embedding model, widen the retrieval window.

A measured baseline over labelled questions against a live corpus of vendor documentation
illustrated this. Retrieval was semantic; the reranker was `qwen3-reranker-8b`.

Hit-rate did not improve. Mean reciprocal rank (MRR) improved slightly, while mean context
relevance declined. Some questions improved and others worsened, without changing which questions
had a hit. The reranker reorders what was already retrieved. It cannot reach what was not.

The recall diagnostic explains why: **a meaningful share of expected documents was never
retrieved**, even with a wider retrieval window. The curve plateaued, so widening the window
further did not help either. Better ranking could recover only a small part of the gap.

The conclusion was blunt: **the gap is recall, not ranking.** And the unreachable documents
were disproportionately spreadsheets, slide decks, tables inside documents, and image-heavy PDFs.
That is not a retrieval problem. It is a **corpus problem**, and it happened upstream of anything a
ranker can influence.

One measurement on one corpus is not a law of nature. But the diagnostic is cheap, and running it
before buying a reranker is almost always worth an afternoon.

## Why a curated corpus retrieves better

RAG quality is bounded by what went into the index. Four things routinely go in badly.

**Chunk boundaries are accidents.** A chunker splits on token count or headings, not on where one
idea ends. A concept split across two chunks embeds as two partial ideas, and neither vector is a
good match for a question about the whole.

**Boilerplate dilutes every vector.** Copyright lines, page footers and confidentiality notices are
in every chunk of every document. They contribute nothing and they pull embeddings toward each
other, which flattens the distinctions ranking depends on.

**Duplicates split the signal.** The same document under three filenames means three near-identical
regions of vector space competing, and none of them decisively winning.

**Structured formats convert badly.** A table flattened into prose, or a slide reduced to its title,
produces text that no longer says what the original said. This was the dominant cause above.

Hive addresses all four before anything is embedded:

| Hive mechanism | What it fixes |
|---|---|
| `hive-ingest` scan, SimHash near-duplicate scan, and version families | accounts for every file, flags exact and near-duplicate documents, groups format/version variants, excludes credential files, and masks secrets |
| `hive-ingest` extractors (`hive-reader` Docling/CLIP/PaddleOCR-VL, sheets, diagrams), `hive-dbparse`, and `hive-apispec` | preserves tables, spreadsheet field mappings, diagram shapes/screenshots, DOCX tracked changes, database schemas, and API specs verbatim as structured records |
| `hive-ingest` bloat removal and browser-PDF cleanup | strips headers, footers, copyright notices, TOC entries, code gutters, and repeated pictures with an inspectable, restorable removal list |
| Assistant card writing + split planning + Hive App review | one reviewed concept per card, kept under 40 KB with a soft cap of 6 substantive source documents (`plan-splits` plans hub-and-child splits above it), citing exact records, so **a card is already a chunk** |

That last row is the important one. You are not chunking a card. A card is a single reviewed
concept with a title, a description, and its own provenance. Embedding it produces a vector that
means one thing.

For existing scripted pipelines, [`hive-prep`](../reference/hive-prep.md) *(deprecated)* still
provides scan, dedup, conversion, and boilerplate stripping. `hive-gen` distillation is also
[deprecated](../reference/hive-gen.md#deprecated-model-stages); that section names the replacement
route.

## What Hive does not do

Stated plainly so nobody wires it in expecting the wrong thing.

Hive has **no embedding model, no vector store and no similarity search**. It is not a RAG system
and does not become one. If you point it at your documents and expect semantic search, you will be
disappointed.

Nor does it fix a RAG system by itself. It produces a better corpus. Somebody still has to curate
and review it, and that is genuine work: tools extract and propose, and a person approves what
enters the corpus. If nobody will do that, this will not help you.

## Wiring it in

Hive replaces your ingestion, not your retrieval.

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
    accTitle: Hive replaces ingestion, not retrieval
    accDescr: Before, documents are chunked and embedded into a vector index your app queries. After, hive-ingest and human review turn documents into cards in git; the same embedder and vector index consume the cards, and hive-serve can also serve cards and records by id to an agent.
    subgraph before["Before · existing RAG ingestion"]
        direction TB
        before_docs["Documents"] --> chunker["Chunker"] --> before_embed["Embedder"]
        before_embed --> before_index[("Vector index")] --> before_app(["Your app"])
    end
    subgraph after["After · Hive replaces ingestion"]
        direction TB
        after_docs["Documents"] --> ingest["hive-ingest"] --> review{{"Draft and<br/>human review"}} --> cards[("Cards · git")]
        cards --> after_embed["Embedder"] --> after_index[("Vector index")] --> after_app(["Your app"])
        cards --> serve["hive-serve"] --> agent(["Agent · by id"])
    end
    before_app ~~~ after_docs
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class review gate
    class before_embed,after_embed model
    class before_index,after_index,cards store
    class before_app,after_app,agent actor
```

Cards are plain markdown with YAML frontmatter, so any pipeline that reads a directory of markdown
can consume them. One file, one chunk, no splitting.

Two things you get for free by doing it this way.

**Facets become hard filters.** Frontmatter carries `product`, `platform` and `version`.
Similarity search cannot guarantee a boundary, because a vector index has no notion of "must not".
A metadata filter can constrain retrieval. For client metadata, follow [the path-derived scope
contract](../reference/hive-serve.md#the-resolver) rather than trusting a frontmatter claim, and keep
[retrieval context distinct from authorization](serving-cards.md#identity-and-what-it-is-not).

**Corrections work without re-ingesting.** When a card goes stale, a correction card overlays it
rather than editing it. Re-embed one card, not the corpus, and keep the audit trail of what changed
and when.

You can also run both retrieval paths against the same corpus: your vector index for open-ended
questions, and `hive-serve` for resolution by id with corrections attached. They are not exclusive.

## Is this your problem? A diagnostic

Before changing anything, measure. This costs an afternoon and it tells you whether the rest of the
page applies to you.

1. **Build a labelled set.** Forty real questions, each with the document that should answer it. Not
   generated questions. Real ones, from real users.
2. **Measure hit@k for k in 1, 5, 8, 20, 30.** Deterministic, no judge model needed. Just: is the
   expected document anywhere in the top k?
3. **Read the curve.**

| What you see | What it means |
|---|---|
| Plateaus well below 1.0 | **Recall ceiling.** Those documents are unreachable. Ranking cannot help. Fix ingestion |
| Climbs steadily to near 1.0 by k=30 | **Ranking problem.** A reranker may genuinely help you |
| High at k=1 already | Retrieval is fine. Your problem is elsewhere, probably in the prompt or the generation step |

The first row is the common one, and it is the one where a reranker is sold and does nothing.

Hive ships the harness for this under `tooling/hive-serve` (`run_eval`). The question sets are
corpus-specific and live with your corpus, not with the tool.

## Which mode is right for you

| | Hive as the system | Hive in front of RAG |
|---|---|---|
| You have | no working retrieval yet | a RAG system that underperforms |
| Change to your stack | replaces it | replaces ingestion only |
| Retrieval style | id and keyword, deterministic | semantic, as now |
| Best when | correctness matters more than coverage | coverage matters and the corpus is the bottleneck |

They are not exclusive, and starting with the second is a smaller commitment. If curated cards
improve your existing system's recall, you have an evidence-backed reason to go further. If they do
not, you have learned that cheaply.
