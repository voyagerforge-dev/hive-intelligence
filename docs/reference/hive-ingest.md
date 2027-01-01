# hive ingest

Local ingest CLI and stdio MCP server. Package `hive.ingest`, installed with
`pip install "vf-hive[ingest]"`. This reference also covers the two deterministic schema/API
parsers: [`hive apispec`](#api-specifications) and [`hive dbparse`](#database-schemas).

Run `hive ingest <command> --help` for exhaustive flags. For the step-by-step workflow, see
[Building a corpus](../guides/building-a-corpus.md).

## Global CLI options

Pass global options before the subcommand:

```bash
hive ingest [--jobs-dir DIR] [--reader-url URL] [--reader-api-key-file FILE] \
  [--docling-url URL] [--docling-api-key-file FILE] <subcommand> ...
```

- `--jobs-dir`: job store directory (default `$XDG_STATE_HOME/hive-ingest/jobs` or
  `~/.local/state/hive-ingest/jobs`). Empty values are refused. With a
  [corpus store](corpus-store.md), the default is `<store>/data/ingest-runs/` and a folder outside
  `<store>/data` is refused.
- `--reader-url` / `--reader-api-key-file`: unified GPU reader service
  ([`hive-reader`](../../tooling/hive-reader/README.md)); falls back to local Docling when omitted.
  Mutually exclusive with legacy `--docling-url` / `--docling-api-key-file`.

## CLI subcommands (task-indexed)

### 1. Scan, file ledger, and coverage

| Command | Purpose |
|---|---|
| `scan <folder> [--routing FILE]` | Inventory every file into a new job, exclude credential files, and group version families |
| `coverage <job>` | Report file counts by state, handler, and actor; exits non-zero if any file is unhandled |
| `serve` | Run the stdio MCP server for assistant-driven ingest |

### 2. Decision ladder, reuse, and human queue

| Command | Purpose |
|---|---|
| `decide <job> [--model ID] [--reference PATH] [--[no-]prewriting-llm]` | Settle open routing and sheet questions with code, optional reference reuse, and optional Jev (`--no-prewriting-llm` is default with `--reader-url`) |
| `pending <job> [--limit N]` | List decisions waiting for the assistant |
| `answer <job> <decision> <choice> --reason TEXT [--confirmed LABEL]` | Record the assistant's answer to a waiting decision |
| `queue <job>` | List items waiting for a person (four kinds only: `disagreement`, `failed-check`, `card-override`, `unhandled-file`) |
| `settle <job> <decision> <choice> --reason TEXT` | Record a person's final answer to a person-queue item |
| `apply-rules <job> [--dry-run]` | Apply standing disagreement rules from prior answers with zero model calls |
| `build-reference <sources...> --out FILE` | Compile published `decisions.jsonl` files or corpus `ingest-runs/` into a compact per-kind reference index |
| `replay-calibrate <decisions.jsonl> --model ID --out FILE [--max-spend USD]` | Replay human/assistant answers against a candidate Jev model to calibrate floors |

### 3. Extract exact records

| Command | Purpose |
|---|---|
| `extract <job> [paths...] [--namespace NS]` | Build document records (DOCX, PPTX, PDF, HTML, MD, TXT) with CriticMarkup tracked changes and keep-only bloat removal |
| `restore <job> <element> --reason TEXT` | Restore a left-out boilerplate element back into its record |
| `extract-sheets <job> [paths...] [--namespace NS]` | Build field-mapping records and table records from `.xlsx` and `.csv` files; flags bulk and near-duplicate table records as non-blocking warnings |
| `elements <job> <document> [--state STATE] [--offset N] [--limit N]` | Page elements (`recorded`, `left out`, `gap`) of one extracted record |
| `diagrams <job> [paths...] [--namespace NS] [--reference PATH] [--[no-]flat-diagrams]` | Read VSDX, PPTX, EMF, WMF, and raster drawings/pictures into diagram records |
| `diagram-elements <job> [--state STATE] [--offset N] [--limit N]` | Page extracted shapes and pictures of a job |
| `pictures <job> [--limit N]` | List waiting pictures with their local `view` paths for transcription |
| `transcribe <job> <file.json>` | Submit picture transcriptions from a JSON list |
| `apispec <job> [--out DIR] --product PROD [--id-prefix P] [--plugin PY]` | Build `dbobject` API records from files claimed by the `api` handler into `DIR/db/`; `DIR` is the product folder (for example `concepts/<product>`) and `P` is its id below `concepts/` (default `PROD/api`). For that layout pass `--id-prefix PROD`; the default gives ids that resolve to no file. With a [corpus store](corpus-store.md), leave both out |

### 4. Corpus gaps, placement, typed links, splits, and verification

| Command | Purpose |
|---|---|
| `gaps <corpus> [--scope S] [--eval-reports DIR]` | Build a deterministic gap map of uncovered taxonomy topics, thin cards, and eval misses |
| `place <job> <elements...> --corpus DIR --scope S [--model ID] [--reference PATH]` | Place record elements onto candidate cards; tracks `unplaced_documents` so no document is skipped |
| `changes <job> [--limit N]` | List placements waiting for a card target or proposed change |
| `write <job> <file.json> [--verifier auto\|reader\|local-ml\|none]` | Submit proposed changes and deferred targets from a JSON list. Runs the same checks as `verify-cards` on proposed card text before committing; refuses the whole write (exit `1`, `blocked: true`) on a blocking `exact_id_missing` or blocking `nli_contradiction` and returns findings (warnings do not block) |
| `plan-splits <corpus> [--scope S] [--job ID] [--card ID] [--max-docs 6] [--embedder auto\|reader\|local-ml\|tfidf]` | Plan hub-and-child (`part_of`) splits for concept cards above the source fan-in cap (default `6` substantive docs `>= 400` bytes). `auto` tries `hive-reader` (`/v1/text/embed`), then optional `vf-hive[local-ml]` CPU ONNX (`BAAI/bge-small-en-v1.5`, only if its weights are already cached), then deterministic TF-IDF Ward. Writes nothing into the corpus and persists zero embeddings |
| `verify-cards <corpus> [--records DIR] [--card ID]... [--prefix PREFIX] [--verifier auto\|reader\|local-ml\|none] [--json]` | Verify concept and client cards against their cited raw source records (100% read-only, offline-safe). Runs the deterministic Exact-ID Existence Gate (blocks on missing concrete identifiers) and optional local NLI contradiction and dropped-caveat audits. Uses the global `--reader-url` / `--reader-api-key-file`. Exits `1` on a blocking finding or when it refuses to run, else `0` |
| `build-links <corpus> [--apply]` | Propose (or apply with `--apply`) deterministic cross-tier typed `links:` across a corpus |

## Use it from an assistant

Configure `hive ingest serve` (passing `--reader-url` if you run `hive-reader`) as a local stdio
MCP server. It exposes **20 tools** mirroring the CLI:

| Group | MCP tools |
|---|---|
| Inventory | `scan_folder`, `coverage` |
| Decisions | `decide`, `pending_decisions`, `answer_decisions`, `person_queue` |
| Extraction | `extract_documents`, `extract_sheets`, `list_elements`, `run_apispec`, `extract_diagrams`, `list_diagram_elements`, `pending_pictures`, `transcribe_pictures` |
| Placement, gaps & verification | `find_gaps`, `place_record`, `pending_changes`, `write_changes`, `plan_splits`, `verify_cards` |

These operations have no MCP tool and run only from the CLI: `settle` (answering the person
queue), `restore` (restoring a left-out boilerplate element), `apply-rules` (settling items
that standing disagreement rules cover), `build-links`, `build-reference`, and `replay-calibrate`.

## Safety, escalation, and reuse rules

### Credential exclusion and secret masking

- **Credential files excluded at scan:** Private keys, certificates, `.env` files, password stores,
  and archives or Office packages containing credential files are excluded before any handler or
  model sees them.
- **Secret masking inside text:** Tokens, API keys, passwords, and two-column key/value secret rows
  (including inside DOCX tracked changes) are masked in extracted records. Masked values never
  reach a model.

### Keep-only boilerplate and element ledgers

Every extracted element ends in one of three states: `recorded`, `left out`, or `gap`. Nothing is
dropped silently. Boilerplate removal is **keep-only**: grey-zone passages stay in the record
rather than escalating to an LLM, and any removed element can be brought back with `restore`.

### Bulk and near-duplicate table guards

Table extraction keeps every row and every cell, and runs the same content check as always. Two
non-blocking warnings surface oversized dumps and near-duplicate tables in both `extract-sheets`
and the `coverage` job summary (CLI and MCP output, alongside `placements.unplaced_documents`):

- **Bulk table flag (`counts.bulk`, `bulk_tables`):** When a table record has more than `10,000`
  total rows (`BULK_TABLE_ROWS`, the same constant as `hive serve`'s
  summary-only cap), `record.yaml` marks `counts.bulk: true` (`false` at `10,000` rows or
  fewer). `bulk_tables` lists each flagged table's record id, `source_file`, `rows`, and `cells`.
- **Near-duplicate flag (`duplicate_tables`):** Two table records, or two mapping records, in the
  same job are flagged as a pair when their sheet headers are equal, their total row counts differ by at most one row
  or `1%` (`0.01`) of the larger count, whichever is larger, and the overlap of their bottom-k
  sketches of normalized row hashes is at least `0.95`. The sketch of a table is its `1,000` smallest distinct row hashes (`sketch_size`), built by streaming
  `rows.jsonl` line by line, so a full table is never held in memory. A table with at most `1,000`
  distinct rows keeps every row hash, so its comparison is exact. To compare two sketches, take the
  `1,000` smallest hashes of their union and measure the share that both sketches hold. A single
  added or removed row does not shift any other row's hash. `duplicate_tables` lists record id
  pairs (`left`, `right`) with their `overlap` and their `kind` (`table` or `mapping`). A mapping
  record is compared only with other mapping records, never with a table record, and is never
  flagged bulk. Records with no detected header row form one group of their own, compared under the
  same rules. A record with no data rows has nothing to compare and is not listed.
- **Comparison cap and unreadable records (`duplicate_scan_skipped`):** Records are compared
  pairwise inside a group of one kind that shares equal sheet headers. A group of more than `100`
  records (`max_group`) is not compared, and `duplicate_scan_skipped` lists it with its `kind`,
  record count (`tables`), first columns, and a reason, so nothing is skipped in silence. A group of
  `100` records or fewer is compared in full. A record whose `rows.jsonl` is missing or cannot be
  read is listed the same way, with its `record` id, and never fails the summary.
- **Sketch cache:** Each sketch is built once and kept in the job directory, at
  `sketches/<kind directory>/<name>/<version>.json`. It is a derived file that never enters a
  record, so the published record is unchanged. Later `coverage`, `scan` and `extract-sheets` calls read the cached
  sketches and the `record.yaml` headers, and not `rows.jsonl`. A missing or corrupt cache file is
  rebuilt from the rows. The cache holds the `extracted` value of `record.yaml` and the size and
  modification time of `rows.jsonl`, so rows that were rewritten never reuse an old sketch.
  Concurrent writers use unique temporary files and rename them into place. A cache that cannot be
  written is skipped and never fails a summary.

Neither flag blocks extraction, placement, or coverage, and neither drops any row or record.

### The two floors of a Jev answer

When `decide` calls a calibrated Jev model on a Choice or Noul question, the probability of the
chosen option is evaluated against two per-kind floors:

1. **At or above `act`:** Jev settles the question alone (if that option is allowed to auto-settle).
2. **Between `lean` and `act`:** Jev takes a side, and the assistant decides; a disagreement goes
   to standing rules (`apply-rules`) or the person queue.
3. **Below `lean`:** Jev takes no side, and the assistant decides (or the item routes to the person
   queue under `--no-prewriting-llm`).

When `--reader-url` is provided, `--no-prewriting-llm` defaults to on: unsure handler and sheet
questions go to the person queue, and unsure geometric diagram edges are marked `unverified`.

### Reference reuse boundaries

Passing `--reference` reuses published `decisions.jsonl` answers by content fingerprint across
Grow runs. Reuse obeys authority order (`person` > `claude` > `jev`), skips cancelled or
conflicting fingerprints, and never reuses credential exclusions blindly.

### Optional local ML extra (`[local-ml]`)

The `ingest` extra includes zero ML runtimes or model weights. Install
`vf-hive[local-ml]` (`onnxruntime`, `tokenizers`, `huggingface-hub`, `numpy`) for CPU-only
ONNX text embeddings (`BAAI/bge-small-en-v1.5`, MIT) and NLI verification
(`MoritzLaurer/DeBERTa-v3-xsmall-mnli-fever-anli-ling-binary`, MIT, int8 ONNX), or point at
`hive-reader` with `--reader-url`. Embeddings exist only in RAM during `plan-splits` and are
never written to disk.

An `NliScore` carries `entailment` and `not_entailment`. A 3-class model (the `hive-reader`
backend) also fills `neutral` and `contradiction`, and `not_entailment` is their sum. The binary
xsmall model fills only `entailment` and `not_entailment`, and leaves `neutral` and
`contradiction` as `None`, because it cannot tell an unrelated pair from a contradicting one.
`hive-reader` refuses a verify model that is not 3-class.

`plan-splits` writes nothing into the corpus and persists zero embeddings. `--embedder auto`
stays offline for local-ml: it uses the pinned ONNX weights only if they are already in the
Hugging Face cache, and otherwise falls back to TF-IDF. An explicit `--embedder local-ml` fetches
the pinned ONNX weights (about 130 MB) from Hugging Face into that cache on first run.

With `--embedder auto`, the `embedder` label of the plan names the backend that ran. If a
configured reader is skipped, the label says why, for example
`tfidf (reader at <url> does not advertise embed)`. If the chosen backend fails while planning,
the run falls back to TF-IDF and the label reads `tfidf (fell back from <backend>: <error>)`.

### Card verification (`verify-cards`)

`verify-cards` (and MCP `verify_cards`) checks cards under `concepts/` and `clients/` against their
cited raw source records without modifying any file, persisting embeddings, or sending card text to
external LLMs:

Cards are read as Markdown (CommonMark with tables). Code blocks, link targets, reference
definitions, HTML comments, tracked deletions and record citations are never read. Inline code is
read for identifiers, but a paragraph or list item that is only code is not a claim. Sections
headed `Related`, `Related cards`, `Citations`, `Sources`, `References`, `Links` or `See also` are
skipped, subsections included. A finding carries the card's heading path (`card_section`), and an
NLI or caveat finding the cited element (`source_anchor`), where there is one.

- **Exact-ID Existence Gate (always on, zero ML):** Checks concrete technical identifiers on each
  card against its cited source records (case-exact, with token boundaries, relaxed only as listed
  below). Missing identifiers emit a blocking `exact_id_missing` finding (exit `1`). When a card
  mixes record citations with non-record `sources:` entries, missing identifiers downgrade to
  `warn` with `partial_sources: true` (also set on `nli_contradiction` and `nli_not_entailed`
  warnings) instead of blocking against a partial source set. The gate relaxes exact matching in
  these cases:
  - A structured token (one with `:`, `.`, `_` or `/`) may match across whitespace inside one
    `|`-separated table cell, because PDF export wraps long identifiers mid-word. A plain name
    gets that allowance only right after `:`, `.` or `/`. Ordinary prose lines never get it, so
    `Customer Account Number` in prose does not satisfy `CustomerAccountNumber`.
  - A dotted token matches as a prefix of a longer source token: `order.extended` matches
    `order.extended.size`.
  - A REST path that starts with `/api/` also matches after one leading path component.
  - Spaces that PDF export inserts around `_` and `::` in the source are repaired before matching.
  - The card side drops template placeholders (`{{..}}`, `<..>`, `%..%`) before scanning.
  - The shared identifier extractor rejects REST fragments with an unbalanced `{`. It does this on
    the card and the source side, and in the hive-gen exact index.
  - Long all-caps words with no digit are plain English, so the gate skips them.
  - "Text in the picture:" OCR lines are excluded from NLI premises and caveats.
  - Caveat mining skips raw `row:` table dumps and neutral title-case headings that have no verb.
    It keeps all-caps lines and lines with a cue such as `not`, `must`, `only`, `deprecated` or
    `warning:`.
  - A card that cites a record which does not resolve, besides one that does, is checked against
    the resolved records only. Its missing identifiers are `warn` with `partial_sources: true`.
    A 3-class contradiction against a resolved record still blocks.
    A record-shaped `sources:` entry that is not a valid versioned id, such as `product/doc/name`
    without `@version`, or any `kind: record` entry with a bad ref, counts the same way. It
    emits an `unresolved_citation` warning that names the ref.

  Cards with no cited source records are skipped and counted in `cards_without_citations`. Cards
  whose citations all fail to resolve are counted in `cards_skipped_unresolved`, which the summary
  line shows.
- **Refusals (exit `1`):** a corpus with no cards, or a `--card` or `--prefix` that matches no card.
  Also any selected card (concept or client) that cites a record found nowhere while the shared
  records folder is missing (`--records` omitted and `<corpus>/sources` absent) or holds no record.
  Pass `--records DIR` to name the folder that holds `<product>/doc|mapping|table|diagram`
  records. A client card that cites only its own `clients/<client>/` records needs no shared
  folder. A citation to a stale anchor or version of a record that does exist is only an
  `unresolved_citation` warning.
- **Optional NLI Audit (`--verifier auto|reader|local-ml|none`, default `auto`):**
  - `auto` uses `hive-reader` (`/v1/text/verify`) when `--reader-url` advertises `verify`, else
    uses `vf-hive[local-ml]` only when its pinned ONNX weights are already cached locally
    (never downloading in `auto` mode), else falls back to `none`.
  - A 3-class backend (`hive-reader`) emits a blocking `nli_contradiction` on a pure record card
    when a claim's contradiction score is `>= 0.80` and its best entailment score is below `0.75`.
    When a card mixes record citations with non-record `sources:` entries (a hybrid card),
    `nli_contradiction` downgrades to `warn` with `partial_sources: true` and `enum_default_check`
    still runs. An unresolved or malformed record citation does not downgrade it. A binary backend
    (`DeBERTa-v3-xsmall` int8 ONNX) emits `nli_not_entailed` warnings (`entailment < 0.50`) and
    never emits `nli_contradiction`.
  - The `hive-reader` client clips each premise and each hypothesis to 32,000 characters before it
    posts to `/v1/text/verify`, so one oversized cited source does not abort the run.
  - A targeted `enum_default_check` warns when a claim asserts `default`, `only`, or `always` on an
    `UPPER_SNAKE` option that shares a premise with sibling options without direct binding.
  - Source caveat sentences (`must`, `only if`, `unless`, `default`, `cannot`, `warning`, limits,
    and timeouts) that the card does not entail (`entailment < 0.75`, for both backends) emit
    non-blocking `dropped_caveat` warnings. These findings in the report are the review queue:
    `verify-cards` never writes a file.

### Write-time verification (`write` / `write_changes`)

Before `write` (and MCP `write_changes`) commits any proposed card text, it runs the same
`verify-cards` checks against that proposed text and its cited records (the placed element plus
the `sources:` of the target card). Frontmatter on the proposed text counts only for a `new
concept`, where the text is the whole card. On an existing card the text is checked in full as card
body, so frontmatter in it cannot soften a block or hide an identifier.

Two kinds of change are not checked. A `correct` change is a request for a person, not card text.
An `extend` or `fill a gap` on an existing card with no `sources:` is skipped, as `verify-cards`
skips such a card. If the target card or the saved placement settings of the job cannot be read,
the write is refused with the reason and commits nothing.

The check uses `--verifier auto|reader|local-ml|none` (default `auto`) and the global
`--reader-url` / `--reader-api-key-file`. In `auto` mode it calls no external LLM and downloads no
weights.

- **Blocking defects refuse the whole write:** When any proposed change in the batch produces a
  blocking `exact_id_missing` or a blocking `nli_contradiction`, zero changes are committed
  (`blocked: true`, `written: 0`), the card file and job state remain unchanged, findings are
  returned in `findings`, and the CLI exits `1`. One bad change applies none.
- **Warnings do not block:** Non-blocking findings (`partial_sources` downgrades on hybrid or
  partially resolved cards, `dropped_caveat`, `enum_default_check`, `nli_not_entailed`, and
  `unresolved_citation`) allow the write to commit (`blocked: false`, CLI exit `0`) and are
  returned in `findings` alongside `blocking_count`, `warning_count`, and `counts_by_kind`.

### The Jev key

`hive ingest` reads `HIVE_INGEST_TYPESAFE_API_KEY` from the environment and has no other source:
it does not read `pass`, and it does **not** read `hive serve`'s `TYPESAFE_API_KEY`. The operator's
Hive key is sealed in SOPS, so run the command under `sops exec-env`, which sets the variable for
that command only:

```bash
sops exec-env <voyagerforge-infra>/secrets/voyager-desk/typesafe-hive.enc.env '<command>'
```

`<voyagerforge-infra>` is the operator's checkout of the repository that holds the sealed secrets.
With the variable unset or blank, a run that needs Jev stops and prints this form. The key is held
in memory only, is never printed or logged, and an error that echoes it is redacted.

## API specifications

`hive apispec` (in the base `vf-hive` install) deterministically converts
OpenAPI 3, JSON Schema, XSD, WSDL, and Postman collections into `dbobject` records with zero model
calls and no `config.py`. Run `hive apispec <command> --help` for full details.

```bash
hive apispec build --src <specs-dir> --out <concepts>/<product> --product <product> \
  --id-prefix <product> [--plugin <rules.py>]
hive apispec check --src <specs-dir> --out <concepts>/<product> [--plugin <rules.py>]
```

With a [corpus store](corpus-store.md), `build` and `hive ingest apispec` can omit `--out`: records
go to `<store>/data/concepts/<product>/db/` with id prefix `<product>`. `check` still needs `--out`.

- **Layout:** `--out` is the parent of `db/`, and `--id-prefix` is its id below `concepts/`. Use
  `--out concepts/<product> --id-prefix <product>` so `find_db_objects` finds the manifest and
  `get_card` loads the ids. The default prefix `<product>/api` gives ids that resolve to no file.
  `hive apispec` replaces `db/` whole and refuses one it did not write, so use this layout for an
  API-only product, not one that also holds `hive dbparse` output.
- **Strict round-trip gate:** `build` and `check` verify every parsed operation, schema, and key
  round-trips cleanly; any unparsed item or residual key fails the run.
- **Credential scrubbing:** Removes credentials from auth blocks/headers and masks secrets in text.
- **Plug-in seam (`--plugin`):** Optional Python hook for corpus-specific grouping or naming rules.

## Database schemas

`hive dbparse` (`pip install "vf-hive[dbparse]"`) deterministically converts Oracle/DB2 DDL
trees or MySQL `information_schema.COLUMNS` `.xlsx` workbooks into OKF `dbobject` cards plus a
manifest, with zero model calls and no `config.py`. Run `hive dbparse --help` for full details.

```bash
# Oracle / DB2 DDL tree
hive dbparse --src <ddl-root> --out <concepts>/<product>/db --product <product> [--limit-modules N]

# MySQL information_schema.COLUMNS workbook
hive dbparse --info-schema <columns.xlsx> --out <concepts>/<product>/db \
  --product <product> [--snapshot LABEL]
```

- **Verification gate:** Reconciles tables, views, indexes, constraints, and PL/SQL packages across
  dialects and reports unparsed statements, duplicates, and unattached objects in JSON output.
- **System schema filtering:** `--info-schema` skips MySQL system schemas (`mysql`,
  `information_schema`, `performance_schema`, `sys`) automatically and stamps optional
  `--snapshot` labels.
- **Placement:** Write output under `concepts/<product>/db/` so `hive serve` indexes it in the
  on-demand `find_db_objects` tier rather than the concept browse list. With a
  [corpus store](corpus-store.md), omit `--out` to write `<store>/data/concepts/<product>/db/`.
