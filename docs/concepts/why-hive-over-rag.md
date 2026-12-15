# Why Hive over traditional RAG

Hive Intelligence exists because most retrieval failures in technical support and engineering
corpora happen before a query ever reaches a ranker. Traditional retrieval-augmented generation
(RAG) chunks raw files, embeds them into a vector database, and guesses top-k similarity at query
time. Hive replaces that with small, human-reviewed Markdown cards, exact source records in Git,
and deterministic retrieval code.

## Where traditional RAG breaks down

When an engineering RAG system returns wrong or incomplete answers, teams usually swap the
embedding model or add a reranker. Four upstream corpus problems defeat ranking improvements:

1. **Chunk boundaries split ideas.** Splitting by token count cuts a procedure or rule in half.
   Neither chunk embeds as the complete concept.
2. **Boilerplate dilutes vectors.** Repeating page headers, footers, and legal notices pull
   unrelated chunks closer in vector space.
3. **Structured files flatten badly.** Spreadsheets, field mappings, database schemas, API
   specifications, and diagrams lose structure when converted to plain text chunks.
4. **Silent drift corrupts answers.** When a rule changes or two versions of a guide sit in the
   index, similarity search returns both with no audit trail of which one is current.

## How Hive differs

Hive treats knowledge curation as version-controlled engineering work and keeps serving simple.

| Dimension | Traditional RAG | Hive Intelligence |
|---|---|---|
| Storage | Vector database + chunk store | Plain Markdown cards and exact records in Git |
| Serving retrieval | Embedding model + ANN search + optional reranker | Deterministic BM25F + exact-ID index + graph resolver |
| Default serving LLMs | Embedding API or GPU server required | Zero LLM calls, zero embeddings, zero vector DB |
| Operating cost | Per-token API fees or dedicated vector/GPU infra | Works with standard AI subscriptions via MCP |
| Exact tables and specs | Flattened into lossy prose chunks | Preserved verbatim in exact records and `dbobject` cards |
| Corrections and history | Re-chunk and re-embed full documents | Approved `correction` overlays attach automatically |
| Auditability | Opaque similarity scores | Git diffs, cited record IDs, and deterministic traces |
| Human review | Rare or ad hoc | Built-in review gate through Hive App before serving |

## Why zero serving LLM matters

By default, `hive-serve` makes no model calls and holds no API key. Your assistant already has a
reasoning model through your existing AI subscription or local setup. Hive's job is to deliver the
exact cards, approved corrections, database schemas, and verbatim source rows that the assistant
needs.

This design gives you three practical properties:

- **Predictable answers:** The same query against the same commit returns the same candidate list.
- **No extra inference bill:** Serving runs on a small CPU process with no embedding pipeline.
- **Debuggable misses:** If a card does not appear for a query, you fix the card's title, tags, or
  description in Git instead of tuning opaque vector weights.

## When traditional RAG or hybrid still fits

Hive is not the right tool for every workload. Traditional RAG or a hybrid setup fits better when:

- **Nobody can review cards.** Hive requires human curation and review. If your corpus changes
  hourly without human ownership, automated indexing is cheaper.
- **The corpus is huge and loosely structured.** Open-ended discovery across millions of uncurated
  documents needs semantic recall over raw text.
- **Questions use completely different vocabulary than the corpus.** Default Hive retrieval is
  lexical plus exact-ID matching. If users rarely share terms with card titles, descriptions, or
  tags, semantic embeddings help bridge synonym gaps.

## Using Hive alongside RAG

You do not have to replace an existing RAG system to benefit from Hive. Using Hive as the
ingestion stage in front of your existing vector index fixes the four upstream corpus failures
without changing your query stack.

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
    accDescr: Before, raw documents go through a chunker and embedder into a vector index. After, hive-ingest and human review turn documents into Git cards that feed both the existing embedder and hive-serve.
    subgraph before["Before · existing RAG ingestion"]
        direction TB
        b_docs(["Raw documents"]) --> chunker["Chunker"] --> b_embed["Embedder"]
        b_embed --> b_idx[("Vector index")] --> b_app(["Your app"])
    end
    subgraph after["After · Hive replaces ingestion"]
        direction TB
        a_docs(["Raw documents"]) --> ingest["hive-ingest"] --> review{{"Draft and<br/>human review"}} --> cards[("Git cards")]
        cards --> a_embed["Embedder"] --> a_idx[("Vector index")] --> a_app(["Your app"])
        cards --> serve["hive-serve"] --> agent(["Agent · by ID"])
    end
    b_app ~~~ a_docs
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class review gate
    class b_embed,a_embed model
    class b_idx,a_idx,cards store
    class b_docs,b_app,a_docs,a_app,agent actor
```

Cards are plain Markdown files with YAML frontmatter. Each card holds one reviewed concept, so one
file equals one clean chunk with no arbitrary token splitting. Frontmatter facets (`product`,
`platform`, `version`) become hard metadata filters in your vector store, and you can run
`hive-serve` beside your vector index for exact ID resolution, source records, and approved
correction overlays.

### Diagnose recall before buying a reranker

Before tuning a RAG stack, test whether your problem is recall or ranking:

1. Collect 40 real user questions paired with the expected source document.
2. Measure `hit@k` at `k = 1, 5, 8, 20, 30` with no judge model.
3. Read the curve:

| Curve shape | Diagnosis | Action |
|---|---|---|
| Plateaus well below 1.0 | Recall ceiling | Fix ingestion and structured extraction first |
| Climbs steadily toward 1.0 by `k = 30` | Ranking gap | A reranker or better scoring can help |
| Already high at `k = 1` | Retrieval is healthy | Inspect prompts or answer generation instead |

Next: read [How Hive works](how-hive-works.md) to see the full ingest, review, and serving
architecture.
