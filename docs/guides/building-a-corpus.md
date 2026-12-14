# Building a corpus

Source files in, reviewed cards and exact records out.

This is the part that takes real effort. Extraction runs deterministically where code can read the
structure and escalates only open decisions, while a person always approves what enters the corpus.
That is the trade Hive makes: curation is work, and the system exists to make it verifiable and
sustainable rather than to skip review.

## Before you start

Create a separate git repository for your corpus. Lay it out like this:

```
concepts/
  <product>/
    <card>.md
    corrections/
    db/
clients/
  <client>/
    memory/
    issues/
    documents/      # optional client records (copied from hive-ingest)
    mappings/
    tables/
    diagrams/
sources/            # optional shared records (pointed to by RECORDS_DIR)
  <product>/
    documents/
    mappings/
    tables/
    diagrams/
ingest-runs/        # optional published decisions.jsonl for grow-run reuse
  <scope>/
    <job>/
      decisions.jsonl
```

Keep optional external visual assets (flat diagrams, screenshots, floorplans) in a separate
directory outside the corpus git repository (`ASSETS_DIR`), with `shared/` and `clients/<client>/`
subdirectories.

Point `hive-serve` at `concepts/` (`CONCEPTS_DIR`), and optionally at `clients/` (`CLIENTS_DIR`),
`sources/` (`RECORDS_DIR`), and your external asset directory (`ASSETS_DIR`). Keep the folder name
`sources/`: `hiveingest gaps` and `place` read shared corpus records only from `sources/`.

## Optional: start self-hosted `hive-reader`

For zero pre-writing LLM calls on pictures, tables, and screenshots, run
[`hive-reader`](../reference/hive-reader.md) beside `docling-serve` on a Linux host with a CUDA
GPU:

1. Copy `.env.example` and `compose.example.yml` inside `tooling/hive-reader/`.
2. Build the image and download the pinned model snapshots once:
   ```bash
   docker compose build
   docker compose run --rm hive-reader fetch-models
   ```
3. Start the service and check capabilities:
   ```bash
   docker compose up -d
   curl http://127.0.0.1:5002/capabilities
   ```
4. Pass `--reader-url http://127.0.0.1:5002` (and `--reader-api-key-file` if enabled) to
   `hiveingest`.

With `--reader-url`, `hiveingest decide` disables the pre-writing LLM by default
(`--no-prewriting-llm`). Local CLIP triages pictures, and PaddleOCR-VL-1.6 plus PP-DocLayoutV3
reads table grids and screenshots. Flat diagrams save as `labels-only` records, and unsure
boilerplate stays kept (`bloat-safe-keep`). Unsure handler and sheet questions go to the person
queue.

## Seed run: first ingest for a new corpus

A **seed run** builds the first cards, exact source records, and published decision record for a
new corpus or subject. New setups use [`hive-ingest`](../reference/hive-ingest.md) over local MCP
or CLI and publish reviewed cards through the
[Hive App connector](../reference/hive-app.md#file-notes-through-an-assistant).

```bash
cd tooling/hive-ingest
uv sync --extra dev
```

1. **Scan the source folder into a job ledger.** Every file gets one content-based ledger entry.
   Credential files (including inside ZIP archives and Office packages) are excluded before any
   handler sees them. `scan` flags exact and near-duplicate documents with 64-bit SimHash and exact
   Jaccard similarity without deleting files. It also routes unencrypted MySQL
   `information_schema.COLUMNS` `.xlsx` workbooks to `dbobject` and applies optional
   `hive-ingest-routing.toml` pins:

   ```bash
   uv run hiveingest scan /path/to/source-folder
   ```

2. **Settle open routing questions.** Code settles plain cases, and calibrated Jev
   (`HIVE_INGEST_TYPESAFE_API_KEY` or `pass`, default `jev-1.13.0`) settles confident ones. With
   `--reader-url`, unsure handler questions go straight to the person queue instead of a
   pre-writing LLM:

   ```bash
   uv run hiveingest --reader-url http://127.0.0.1:5002 decide <job>
   uv run hiveingest queue <job>
   uv run hiveingest settle <job> <decision-id> <choice> --reason "..."
   ```

   If a question reaches Jev without a key, `decide` stops with `no Jev key`.

3. **Extract exact, secret-masked records.** Run the extractors for your folder's content types:

   ```bash
   uv run hiveingest --reader-url http://127.0.0.1:5002 extract <job> --namespace <scope>
   uv run hiveingest extract-sheets <job> --namespace <scope>
   uv run hiveingest --reader-url http://127.0.0.1:5002 diagrams <job> --namespace <scope>
   uv run hiveingest apispec <job> --out /path/to/corpus/concepts/<api-product> --product <api-product> --id-prefix <api-product>
   ```

   `extract` preserves DOCX tracked changes as CriticMarkup and extracts pinned `.json` files
   without Docling. For PDFs, it cleans browser code gutters and spaced technical identifiers. It
   precomputes `text_bytes` and `anchors` in `record.yaml` and removes boilerplate with a
   restorable removal list. Run `decide <job>` again afterwards to settle keep-only boilerplate,
   picture triage, and sheet structure questions. Use
   `hiveingest restore <job> <element> --reason "..."` if a left-out element should return. For
   database schemas (Oracle/DB2 DDL or MySQL `information_schema` workbooks), run
   [`hivedbparse`](database-objects.md).

4. **Map gaps, place elements, and check placement completeness.**

   ```bash
   uv run hiveingest gaps /path/to/corpus --scope <scope>
   uv run hiveingest place <job> '<element-id>' --corpus /path/to/corpus --scope <scope>
   uv run hiveingest coverage <job>
   ```

   `place` sends any element Jev does not settle directly to `pending_changes` with ranked
   candidate cards and secret-masked excerpts. The card writer chooses the target and writes the
   change in one pass (`write_changes`). Check `placements.placement_complete` and
   `placements.unplaced_documents` in `coverage <job>` so no extracted document is silently missed.
   `hive-ingest` writes no concept-card prose.

5. **Plan splits for dense concept cards.** Keep concept cards under 40 KB and at most 6
   substantive source documents (ignoring stubs under 400 bytes). Whenever a target concept exceeds
   6 substantive documents, `place` and `pending_changes` emit a deterministic zero-ML Hub + Child
   Sub-Concept Split Plan. You can also run the planner directly over a corpus or job:

   ```bash
   uv run hiveingest plan-splits /path/to/corpus --scope <scope> --job <job>
   ```

   Create a parent hub card listing child ids in `related:`. Name each child card
   `<parent>--<slug>` with a `part_of` link back to the hub.

6. **Copy records, file drafts for review, link, and lint.**
   - Copy the job's `documents/`, `mappings/`, `tables/`, and `diagrams/records/` (into
     `diagrams/`) into `sources/<product>/` (shared) or `clients/<client>/`.
   - Copy card-cited images for on-demand serving into external `ASSETS_DIR` (`shared/` or
     `clients/<client>/`) outside git. List their asset ids in card frontmatter (`assets:`).
   - Publish the job's `decisions.jsonl` into `ingest-runs/<scope>/<job>/decisions.jsonl` if you
     want later grow runs to reuse settled answers.
   - Have your assistant draft or update cards citing the exact record ids and file them through
     the [Hive App connector](../reference/hive-app.md#file-notes-through-an-assistant) for human
     review.
   - After publication, propose deterministic 7-kind typed links, then run the
     [post-promote passes](#post-promote) including `hivegen-citation-lint`:

   ```bash
   uv run hiveingest build-links /path/to/corpus
   uv run hiveingest build-links /path/to/corpus --apply
   ```

## Grow run: incremental ingest on an existing corpus

A **grow run** adds new documents, updates, memories, or corrections on top of an existing corpus
with zero pre-writing LLM calls.

1. **Compile published decision records once** into a compact, secret-free per-kind reference
   index:

   ```bash
   uv run hiveingest build-reference /path/to/corpus --out /path/to/reference-index.json
   ```

2. **Run scan, extract, diagrams, decide, and place with `--reference` and `--reader-url`:**

   ```bash
   uv run hiveingest scan /path/to/new-batch
   uv run hiveingest --reader-url http://127.0.0.1:5002 decide <job> --reference /path/to/reference-index.json
   uv run hiveingest --reader-url http://127.0.0.1:5002 extract <job> --namespace <scope>
   uv run hiveingest extract-sheets <job> --namespace <scope>
   uv run hiveingest --reader-url http://127.0.0.1:5002 diagrams <job> --namespace <scope> --reference /path/to/reference-index.json
   uv run hiveingest --reader-url http://127.0.0.1:5002 decide <job> --reference /path/to/reference-index.json
   uv run hiveingest place <job> '<element-id>' --corpus /path/to/corpus --scope <scope> --reference /path/to/reference-index.json
   ```

   Earlier settled answers reuse automatically under strict authority order
   (`person > claude > jev > code`) with correction cancellation and non-destructive fuzzy-match
   guards. Check `ladder.reused`, `near_duplicates`, and `placements.unplaced_documents` in
   `hiveingest coverage <job>`.

3. **Run `plan-splits`, write new or updated cards, and verify with `hivegen-citation-lint`.**
   `hivegen-citation-lint` resolves every cited record id and flags `SOURCE CHANGED` when a newer
   version modified a cited element. It also emits a non-fatal `WARNING` for any concept card
   citing more than 8 substantive source documents.

See [hive-ingest](../reference/hive-ingest.md#use-it-from-an-assistant) for MCP registration and
every tool, [hive-reader](../reference/hive-reader.md) for local reader setup, and
[hive-apispec](../reference/hive-apispec.md) for standalone API specification builds.

## Scripted preparation route (`hive-prep`, deprecated)

> **Deprecated.** `hive-prep` is deprecated and planned for removal in a later release; new setups
> should use `hive-ingest` above. It remains published for existing scripted runs.
> `hive-ingest` does not yet extract legacy `.doc`, `.xls` and `.ppt` files and replaces no `hive-prep` command in a scripted run
> without an assistant session. See
> [what still uses hive-prep](../reference/hive-prep.md#what-still-uses-hive-prep).

A scripted run also needs a model gateway for the curation pass and any vision pages. Any
OpenAI-compatible endpoint works. See [configuration](../reference/configuration.md).

`hive-prep` converts a pile of source documents into **atomic markdown**: one clean,
single-topic file per source, with metadata frontmatter.

```bash
cd tooling/hive-prep
uv sync --extra dev
```

The commands run in sequence. `hiveprep <command> --help` has the arguments.

| Step | Does |
|---|---|
| `scan` | walk the source tree and write a file inventory CSV with folder-derived hints |
| `dups` | report byte-identical duplicate sets |
| `validate-plan` | check the curation plan is well formed **(gate 1)** |
| `dedup-formats` | collapse same-document format variants, such as `X.doc` beside `X.docx`, so each document has one slug |
| `normalize` | convert the plan's includes to PDF intermediates, through LibreOffice |
| `route` | report how many files land in each conversion tier, without using a GPU |
| `transform` | convert to atomic markdown and strip boilerplate |
| `stamp` | write plan metadata into the frontmatter of the explicit `--atomic` directory |
| `validate-atomic` | check every output is well formed: unique slugs, enums, relations |

Stamping always needs an explicit directory, even when `ATOMIC_DIR` is set for hive-gen:

```bash
hiveprep stamp --plan curation.yaml --atomic ./hive-work/atomic
```

### Gate 1: the curation plan

`scan` and the curation pass produce a plan file listing every source document with a proposed
decision: include, exclude, duplicate-of, supersedes, plus derived metadata.

**Read it. Edit it. Only then continue.**

This is the highest-leverage twenty minutes in the whole pipeline. The plan is one file. Getting it
wrong means distilling documents you did not want, or missing ones you did, and discovering that
after two model stages have run over them.

The design principle underneath: put the intelligence up front in one reviewable artifact, then let
deterministic code do the rest. Everything after gate 1 is ordinary software operating on an
approved decision, which means it is reproducible and explainable.

**Every include needs a `product`.** It is the first segment of the slug that `transform`, `stamp`
and R2 all key on, so there is nothing sensible to assume when it is absent. `validate-plan` reports
a product-less entry here, and names the products your corpus profile declares in `curation.products`
so you can fix it in the plan rather than in the output.

### The tier tally, before `transform`

`route` is a precheck. It reports how many files will go through each conversion tier - text,
vision, passthrough - and uses no GPU and no model doing it.

**Look at the vision count before running `transform`.** That is the one that costs money, and
`route` exists so the bill is a number you approved rather than one you discovered. A tally far
larger than you expected usually means the plan is including scanned material you did not mean to
keep, which is cheaper to fix in the plan than after conversion.

### Boilerplate stripping

`transform` strips copyright lines, page footers and confidentiality notices using regex rules in
`hiveprep/stripper_rules/`. The product ships one generic set, `default.yaml`.

Vendor-specific rules go in `<product>.yaml` beside it and are **opt-in** via `STRIP_PRODUCT`.
They are corpus-side, and they belong with your corpus rather than here, for a reason worth
understanding: rules tuned to one vendor's footers will happily delete another vendor's prose.

Rules are anchored to footer and header *form*, never to a vendor name alone. In a corpus of one
vendor's manuals, that vendor's name appears in thousands of legitimate sentences.

## Legacy Stage 2: atomic markdown to cards (`hive-gen`)

> **Deprecated.** The model stages below (the taxonomy, assignment, and draft distillation) are
> deprecated and planned for removal in a later release; they remain for existing consumers. New
> ingest goes through the [seed run](#seed-run-first-ingest-for-a-new-corpus) and
> [grow run](#grow-run-incremental-ingest-on-an-existing-corpus) routes
> (`hive-ingest` + Hive App connector). [Post-promote](#post-promote) is **not** deprecated; see
> [what is deprecated and what stays](../reference/hive-gen.md#deprecated-model-stages).

`hive-gen` runs two model passes with a gate after each.

```bash
cd tooling/hive-gen
uv sync --extra dev
```

### Gate 2: the taxonomy

Given the documents for one functional area, the model proposes the distinct concepts in them and
which documents cover each. It writes `taxonomy.<area>.draft.yaml` and **stops**.

```bash
CARD_CORPUS_ROOT=/path/to/your/corpus SLICE_AREA=<area> uv run python -m hivegen.run
```

`CARD_CORPUS_ROOT` is your card corpus working tree, and is required: the taxonomy is written there,
not beside the engine. It is a different tree from `hive-prep`'s `CORPUS_ROOT` - that one names the
raw documents going in, this one is the cards coming out.

`hive-gen` numbers its own two gates package-locally, so the terminal disagrees with this page by
one: the run prints `GATE 1` when it proposes the taxonomy, which is gate 2 here, and `GATE 2` when
it writes the drafts, which is gate 3.

Review the draft, edit it, save it as `taxonomy.<area>.yaml`.

Getting the concept list right is most of getting the corpus right, and a list of titles is far
cheaper to fix than a directory of distilled prose. Expect to merge concepts that are really one
thing, split ones that are really two, and delete ones that are an artifact of how a document was
organised rather than a real idea.

### Gate 3: the drafts

Re-run the same command with an approved taxonomy present. The model now reads each concept's
source documents and writes one card per concept into `drafts/`, each carrying `status: draft`.

Review them. Flip the good ones to `status: approved`.

Card bodies are the substance of the corpus, so this is a genuine read rather than a skim. Watch
for over-summarising: the prompt asks for specifics such as parameters and rules to be preserved,
and a card that has lost them is pleasant to read and useless to work from.

### Promotion

```python
from hivegen.promote import promote
promote("drafts", "concepts", "<product>")
```

Approved drafts move into `concepts/<product>/`. Ids are derived from the resulting paths.

### Post-promote

These passes are **not deprecated** and apply to cards however they entered the corpus. In order
(one optional in-tree script for scripted builds, then the installed commands):

```bash
uv run python scripts/product_facet_apply.py concepts/ <atomic_dir> <product> <platform>
uv run hivegen-conformance-pass concepts/
uv run hivegen-citation-lint concepts/ --clients clients/ --records sources/
uv run hivegen-index-generate concepts/
```

`product_facet_apply` stamps the product facet. `hivegen-conformance-pass` normalises frontmatter
and writes the `resource` URL, reading its base from `CARD_BASE_URL`. `hivegen-citation-lint`
resolves every record id in `sources:` and flags changed versions. It also emits a non-fatal
`WARNING` when a concept card cites more than 8 substantive documents (omit `--clients` or
`--records` if your corpus has none). `hivegen-index-generate` regenerates `index.md` at the root
and per product. Optionally run `hivegen-facet-pass` when `TYPESAFE_API_KEY` and
`FACET_TAXONOMY_PATH` are configured.

Then check retrieval and raw-source quality before you serve:

```bash
cd ../hive-serve
CONCEPTS_DIR=/path/to/your/corpus/concepts EVAL_DIR=/path/to/your/corpus/eval \
  uv run python -m hiveserve.run_eval progressive <your-qa-set>
```

For multi-turn raw-source evaluation over live retrieval tools, run
[`hiveserve eval-deep`](evaluating-a-corpus.md). `<your-qa-set>` is a bare set name resolved under
`EVAL_DIR`, or a path to a `.jsonl` file.

## The corpus profile

Everything Hive needs to know that is true of *your* corpus and false of every other one lives in a
single `corpus-profile.yaml`: the functional areas, the sub-slices, the guide-topic vocabulary, the
product folder aliases, and the facet values the validators gate on.

It ships with the corpus, not with Hive, and is found via `CORPUS_PROFILE`, the working directory,
or beside `ATOMIC_DIR` for local input. Document generation with `ATOMIC_SOURCE=r2` ignores
`ATOMIC_DIR`, so use `CORPUS_PROFILE` or the working directory in that mode.
`corpus-profile.example.yaml` at the root of this repository documents every section and, more
usefully, how to get each one wrong.

A missing profile is not an error. It becomes one only when something asks for a vocabulary that
nothing defines, and that error names the setting rather than saying "unknown area".

## Keeping it true

A corpus is not finished when it is built. Cards go stale, and clients turn out to differ from the
general case. That is what [corrections and memory](corrections-and-memory.md) are for.
