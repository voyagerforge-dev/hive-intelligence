# Building a corpus

Use this workflow to turn raw documents, spreadsheets, diagrams, database schemas, and API
specifications into a reviewed OKF corpus in Git. Generated files can stay outside Git in a
[corpus store](#keep-generated-files-outside-git-optional). Every new corpus uses `hive ingest` (with
optional `hive-reader`), deterministic schema/API parsers, `hive-gen` post-promote checks, and
the Hive App connector for human review.

For legacy `hive-prep`, `hive-author`, `hive-zendesk`, and deprecated `hive-gen` model stages, see
[Deprecated packages](../deprecated.md).

## Prerequisites

1. Create a separate Git repository for your corpus (`concepts/`, `clients/`, `records/`,
   `eval/`). Keep it separate from the engine repository.
2. Install `vf-hive[ingest,dbparse]`. The card commands and `hive apispec` come with it. To install
   from a checkout of the engine instead, run `pip install ".[ingest,dbparse]"` at its root.
3. Optional: run the self-hosted [`hive-reader`](../../tooling/hive-reader/README.md) GPU service
   beside `docling-serve` for high-accuracy PDF, table, diagram, and screenshot reading.
4. Optional: supply `HIVE_INGEST_TYPESAFE_API_KEY` (see [The Jev key](../reference/hive-ingest.md#the-jev-key))
   if you use Jev on the ingest escalation ladder.

## 1. Seed run: build your first corpus batch

Run `hive ingest` locally beside your raw source folder (or let an assistant call the same tools
through `hive ingest serve` over stdio MCP).

### Step 1: Scan and verify the file ledger

```bash
hive ingest scan /path/to/raw-folder
hive ingest coverage <job-id>
```

`scan` records every file in a file ledger, excludes credential files (including inside archives
and Office packages), groups version families, and masks secrets inside extracted text.

### Step 2: Settle routing and extract exact records

Settle file-handler questions, extract documents, spreadsheets, diagrams, and API specs, and clear
the person queue:

```bash
hive ingest --reader-url http://127.0.0.1:5002 decide <job-id>
hive ingest queue <job-id>
hive ingest settle <job-id> <decision-id> <choice> --reason "..."

hive ingest --reader-url http://127.0.0.1:5002 extract <job-id> --namespace <product>
hive ingest extract-sheets <job-id> --namespace <product>
hive ingest --reader-url http://127.0.0.1:5002 diagrams <job-id> --namespace <product>
hive ingest apispec <job-id> --out /path/to/corpus/concepts/<product> --product <product> --id-prefix <product>
```

`extract` converts Word, PowerPoint, PDF, HTML, Markdown, and text files into exact records,
preserving DOCX tracked changes as CriticMarkup and removing boilerplate with a restorable removal
list (`hive ingest restore <job-id> <element-id> --reason "..."`).

When `--reader-url` points at `hive-reader`, `decide` defaults to `--no-prewriting-llm`, routing
uncertain handler and sheet questions to the person queue instead of calling an LLM.

### Step 3: Map gaps, place elements, and plan splits

Before drafting cards, inspect corpus gaps, place extracted elements against existing cards, and
check whether any card exceeds the source fan-in cap:

```bash
hive ingest gaps /path/to/corpus --scope <product>
hive ingest place <job-id> <element-ids...> --corpus /path/to/corpus --scope <product>
hive ingest plan-splits /path/to/corpus --scope <product> --job <job-id>
```

- `place` records an `unplaced_documents` summary so no extracted document is silently skipped.
- `plan-splits` checks for concept cards citing more than **6** substantive source documents
  (`>= 400` body bytes) and outputs hub-and-child split plans (`part_of` links).

### Step 4: Draft cards and submit through Hive App

Have your assistant draft concise OKF cards (citing exact record IDs in `sources:`) from the
placement plan and submit each draft through the
[Hive App connector](../reference/hive-app.md#file-notes-through-an-assistant) (`submit_card`).
Reviewers inspect waiting drafts via `list_review_tasks` and `get_review_card`, then approve or
decline them with `decide`. Approved cards publish into the corpus repository via pull request or
outbox.

### Step 5: Compile a reference index for future Grow runs

Publish the completed job's `decisions.jsonl` under `<corpus>/ingest-runs/`, then compile a
compact per-kind reference index:

```bash
hive ingest build-reference /path/to/corpus --out /path/to/corpus/ingest-runs/reference.json
```

## 2. Grow run: add new source folders with zero pre-writing LLM

On every subsequent batch, pass `--reference` alongside `--reader-url`:

```bash
hive ingest scan /path/to/new-folder
hive ingest --reader-url http://127.0.0.1:5002 decide <job-id> \
  --reference /path/to/corpus/ingest-runs/reference.json
hive ingest --reader-url http://127.0.0.1:5002 extract <job-id> --namespace <product>
hive ingest extract-sheets <job-id> --namespace <product>
hive ingest --reader-url http://127.0.0.1:5002 diagrams <job-id> \
  --namespace <product> --reference /path/to/corpus/ingest-runs/reference.json
hive ingest place <job-id> <element-ids...> \
  --corpus /path/to/corpus --scope <product> \
  --reference /path/to/corpus/ingest-runs/reference.json
```

Code reuses prior published decisions by content fingerprint, respects safety boundaries (never
reusing credential exclusions blindly), and keeps LLM calls strictly inside the card-drafting step.

## Schemas and API specifications

Generate `dbobject` cards deterministically with zero LLM calls and keep them under
`concepts/<product>/db/` (excluded from the main concept index and searched on demand via
`find_db_objects`).

### Database schemas (`hive dbparse`)

Parse an Oracle or DB2 DDL tree:

```bash
hive dbparse --src /path/to/ddl-tree --out /path/to/corpus/concepts/<product>/db --product <product>
```

Or import a MySQL `information_schema.COLUMNS` `.xlsx` workbook:

```bash
hive dbparse --info-schema /path/to/columns.xlsx \
  --out /path/to/corpus/concepts/<product>/db \
  --product <product> --snapshot 2026-10
```

`hive dbparse` skips MySQL system schemas automatically, runs a verification gate, and writes both
`dbobject` cards and a manifest. Re-running updates cards deterministically.

### API specifications (`hive apispec`)

Parse OpenAPI 3, JSON Schema, XSD, WSDL, and Postman collections standalone (or via
`hive ingest apispec`):

```bash
hive apispec build --src /path/to/specs --out /path/to/corpus/concepts/<product> --product <product> --id-prefix <product>
hive apispec check --src /path/to/specs --out /path/to/corpus/concepts/<product>
```

`--out` is the product folder (the parent of `db/`), and `--id-prefix` must be that folder's id
below `concepts/`. Without `--id-prefix` the default is `<product>/api`, record ids then name a
path that does not exist, and `get_card` cannot load what `find_db_objects` lists. Use this layout
only for a product that holds API specifications and no DDL: `hive apispec` replaces `db/` whole and
refuses a `db/` that `hive dbparse` wrote.

`hive apispec` strips and masks credentials, runs a strict round-trip verification gate, and refuses
to publish if any key or operation is left unparsed.

## Keep generated files outside Git (optional)

A [corpus store](../reference/corpus-store.md) is a folder outside Git for the files
that Hive generates. Name an existing folder and export it before you run a generator:

```bash
export CORPUS_STORE_DIR=/path/to/store

hive ingest scan /path/to/raw-folder          # the job goes to the store's data/ingest-runs/
hive ingest apispec <job-id> --product <product>
hive dbparse --src /path/to/ddl-tree --product <product>
hive apispec build --src /path/to/specs --product <product>
hive store build                              # dated snapshot with a SHA-256 for each file
```

To serve reviewed cards kept in Git with a snapshot,
[build the search index from both](../reference/corpus-store.md#serve-cards-and-a-snapshot-together).

With the store set, leave `--jobs-dir` and `--out` out of the commands above. Use
`--reference "$CORPUS_STORE_DIR/data"` to reuse the decisions of earlier jobs, so Step 5 needs no
copy. To serve records, copy them out of the job folders as the
[reference](../reference/corpus-store.md) describes.

## Post-promote checks and typed links

After approved cards land in `concepts/` and `clients/`, run the deterministic `hive-gen` and
`hive ingest` passes in order:

```bash
# 1. Propose and optionally apply deterministic cross-tier typed links (stored_in, exposed_by, etc.)
hive ingest build-links /path/to/corpus
hive ingest build-links /path/to/corpus --apply

# 2. Normalise frontmatter, resource URLs, Related, and Citations sections
hive cards conformance-pass /path/to/corpus/concepts

# 3. Verify every cited record ID resolves and check fan-in warnings (> 8 substantive docs)
hive cards citation-lint /path/to/corpus/concepts \
  --records /path/to/corpus/records \
  --clients /path/to/corpus/clients

# 4. Verify cards against cited raw source records (Exact-ID gate + optional local NLI)
hive ingest verify-cards /path/to/corpus --records /path/to/corpus/records

# 5. Lint corrections and client memory chains
hive cards corrections-lint /path/to/corpus/concepts
hive cards memory-lint /path/to/corpus/clients /path/to/corpus/concepts

# 6. Regenerate root and per-product index.md (writes okf_version to root index.md)
hive index generate /path/to/corpus/concepts
```

These commands are read-only or idempotent and run without external LLMs. Pass the global
`--reader-url` before `verify-cards` (or pass `--verifier local-ml`) to enable local NLI contradiction blocking and
dropped-caveat warnings alongside the deterministic Exact-ID Existence Gate. Optionally run
`hive cards facet-pass` if you configured a closed `FACET_TAXONOMY_PATH` and a calibrated System One
model.

To read the approved shared cards in a map or progress tool, write them as linked notes with
[`hive cards export-notes`](../reference/hive-gen.md#linked-notes).

## Keep the corpus true

Knowledge ages. Never edit an established concept card silently to hide a rule change, and never
write unreviewed agent notes straight into Git.

1. **Corrections:** When a shared concept card goes stale, file a `correction` card citing
   `corrects: <card-id>` through the Hive App connector (`submit_card` or `submit_correction`).
   Once a reviewer approves and publishes it (`status: approved`), `hive serve` attaches it to
   every `resolve` bundle for that concept automatically.
2. **Client memories:** When an engineer discovers a site-specific deviation, save a private note
   in `hive serve` with `remember`, mark it with `promote`, and file the reviewed client memory
   draft through Hive App. Published client cards land under `clients/<client>/memory/`.
3. **Superseding:** When a card is replaced, publish the newer card with
   `supersedes: <old-card-id>` and set the old card to `status: superseded`. Keep the old file
   in Git: `hive serve` leaves it out of search, and
   [sends a reader of the old ID to the new card](../reference/hive-serve.md#replaced-and-retired-cards).
   For corrections and memories, `hive cards corrections-lint` and `hive cards memory-lint`
   validate the chain.
4. **Source drift:** Run `hive cards citation-lint` after every Grow run. Any `SOURCE CHANGED` line
   tells reviewers which existing cards cite an element whose newer record version changed.

Next: deploy your corpus with [Serving cards](serving-cards.md) and measure quality with
[Evaluating a corpus](evaluating-a-corpus.md).
