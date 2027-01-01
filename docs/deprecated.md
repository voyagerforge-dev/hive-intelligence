# Deprecated packages

This page covers three things: the old `vf-hive-*` distribution names, the jobs that Hive no longer
does, and the deprecated model stages. **Do not use any of them for new corpora or new
deployments.**

## Replacement map

| Deprecated component | Distribution | Replacement |
|---|---|---|
| [`hive-prep`](#hive-prep) | `vf-hive-prep` | [`hive ingest`](reference/hive-ingest.md) (+ [`hive-reader`](../tooling/hive-reader/README.md)) |
| [`hive-author`](#hive-author), retired | `vf-hive-author` | [Hive App connector](reference/hive-app.md#file-notes-through-an-assistant) |
| [`hive-zendesk`](#hive-zendesk) and its issue journal, retired | `vf-hive-zendesk` | File client `memory` and `issue` cards through [Hive App](reference/hive-app.md#file-notes-through-an-assistant) |
| [`hive-gen` model stages](#hive-gen-model-stages) | `vf-hive` | [`hive ingest`](reference/hive-ingest.md) + [Hive App](reference/hive-app.md#file-notes-through-an-assistant) |
| [Separate `vf-hive-*` distributions](#old-distribution-names) | see below | `vf-hive` |

## Old distribution names

Releases up to 0.12.0 shipped one distribution for each job. Later releases ship one distribution,
`vf-hive`, with one `hive` command. The import packages moved under `hive`.

Version 0.13.0, the first release after 0.12.0, also published one last release under each old
name. It holds no job code of its own. It depends on `vf-hive` at 0.13.0, and it keeps the old
imports and commands working. An old import emits a `DeprecationWarning`. An old command runs
without one. No later release is made under an old name, and a later `vf-hive` does not provide the
old import names. While a `vf-hive-*` name is installed, keep `vf-hive` at 0.13.0, and move the
imports before you upgrade.

| Old distribution | Install instead | Old import | New import | Old command | New command |
|---|---|---|---|---|---|
| `vf-hive-gen` | `vf-hive` (`vf-hive[r2]` to read a source tree from R2) | `hivegen` | `hive.gen` | `hivegen-<name>`, `hivegen-index-generate` | `hive cards <name>`, `hive index generate` |
| `vf-hive-serve` | `vf-hive[serve]` | `hiveserve` | `hive.serve` | `hiveserve serve`, `hiveserve eval-deep` | `hive serve`, `hive eval-deep` |
| `vf-hive-app` | `vf-hive[app]` | `hiveapp` | `hive.app` | `hiveapp` | `hive app` |
| `vf-hive-ingest` | `vf-hive[ingest]` | `hiveingest` | `hive.ingest` | `hiveingest` | `hive ingest` |
| `vf-hive-dbparse` | `vf-hive[dbparse]` | `hivedbparse` | `hive.dbparse` | `hivedbparse` | `hive dbparse` |
| `vf-hive-apispec` | `vf-hive` | `hiveapispec` | `hive.apispec` | `hiveapispec` | `hive apispec` |
| `vf-hive-author` | nothing; see [hive-author](#hive-author) | `hiveauthor` | none | `hiveauthor` | none |
| `vf-hive-zendesk` | nothing; see [hive-zendesk](#hive-zendesk) | `hivezendesk` | none | `hivezendesk` | none |

The `local-docling` and `local-ml` extras of `vf-hive-ingest` are extras of `vf-hive` now.

Shared code moved to `hive.core`. `hivegen.corpus` is `hive.core.corpus` now, and the old import
still works with the 0.13.0 old-name releases. The constant `hiveserve.records.MAX_INDEXED_TABLE_ROWS` is
`hive.core.corpus.BULK_TABLE_ROWS` now. Its old name is gone, so change any code that imports it.

To move a deployment:

1. Replace every `vf-hive-*` pin with one `vf-hive` pin in the same change, with the extras you
   need, such as `vf-hive[serve,ingest]`. Keep `vf-hive-prep` if you still use it.
2. Change the imports and the commands as the table shows. Also change `python -m` module paths, such
   as `python -m hiveserve.calibrate` to `python -m hive.serve.calibrate`.
3. Rebuild the environment or the image from the new pins.

Configuration does not change. Every environment variable and corpus setting keeps its name.

## hive-prep

Scripted raw-document preparation (`scan`, `validate-plan`, `dedup-formats`, `dups`, `normalize`, `route`,
`transform`, `stamp`, `validate-atomic`).

- **Why deprecated:** Replaced by local assistant-driven [`hive ingest`](reference/hive-ingest.md),
  which builds verbatim records, excludes credentials, masks secrets, and enforces a strict file
  ledger.
- **When it is still needed:** `hive ingest` does not yet convert legacy `.doc`, `.xls`, and `.ppt`
  files directly, and it has no route for a scripted run without an assistant session. Existing
  scripted pipelines relying on `hive-prep` can continue running it. Removal waits for both.
- **Key legacy settings:** `CORPUS_ROOT` (must be exported; corpus-profile lookup hint only, not
  `CARD_CORPUS_ROOT`), `CORPUS_PROFILE`, `WORK_DIR` (`./hive-work`), `DOCLING_BASE` /
  `DOCLING_API_KEY` / `PREFER_DOCLING` (`true`), `QWEN_BASE` / `QWEN_API_KEY` / `QWEN_MODEL` /
  `QWEN_TEMPERATURE`, `VISION_MIN_CHARS` (`100`), `LO_JOBS` (`8`), `STRIP_BOILERPLATE` (`true`),
  `STRIP_PRODUCT` (`default`).
- **Breaking note from earlier releases:** Every curation-plan include must declare an explicit
  `product:`; entries without `product` are refused by `validate-plan`, `route`, `transform`, and
  `stamp`.

## hive-author

Standalone HTTP/MCP bridge (`hiveauthor`) that opened GitHub or Forgejo issues for card
submissions using a repository-scoped token. It is retired: 0.12.0 is the last release that runs it,
and the last release under its name only says so.

- **Why deprecated:** Replaced by the
  [Hive App connector](reference/hive-app.md#file-notes-through-an-assistant), which provides
  OAuth sign-in, structured multi-level human review, undo holds, email digests, and managed
  publication.
- **Key settings of 0.12.0:** `FORGE_KIND` (`github` or `forgejo`, required), `FORGE_API` (required),
  `FORGE_REPO` (required), `FORGE_TOKEN` or `FORGE_TOKEN_FILE` (mutually exclusive, required),
  `HOST` (`127.0.0.1`), `PORT` (`8000`), `IDENTITY_HEADER` (`cf-access-authenticated-user-email`),
  `OKF_DEFAULT_OWNER` (`local-operator`).

## hive-zendesk

Support-ticket importer (`hivezendesk`) that fetched closed client tickets from a connector,
distilled `issue` cards under `clients/<client>/issues/`, and relinked them to shared concepts.
This workflow was also called the **issue journal** (formerly `docs/guides/issue-journal.md`). It
is retired: 0.12.0 is the last release that runs it, and the last release under its name only says
so.

- **Why deprecated:** Client `memory` and `issue` notes are now filed through the
  [Hive App connector](reference/hive-app.md#file-notes-through-an-assistant), reviewed in Notes,
  and published under `clients/<client>/memory/` and `clients/<client>/issues/`. Existing `issue`
  cards remain readable by `hive serve`.
- **Key settings of 0.12.0:** `CONNECTOR_BASE` (required), `CONNECTOR_API_KEY`, `CORPUS_PROFILE`
  (exported, for `linking` section), `BIFROST_BASE`, `BIFROST_API_KEY`, `BIFROST_TEMPERATURE`,
  `DISTILL_MODEL` (required unless `--model` passed), `RERANK_MODEL` (`minimax/minimax-m3`),
  `DISTILL_MAX_TOKENS` (`4000`), `CONNECTOR_PAGE_CAP` (`3000`), `CAP_WARN_RATIO` (`0.95`),
  `RESHAPE_WORKERS` (`6`), `RESHAPE_BATCH_SIZE` (`5`), and `R2_ENDPOINT` / `R2_ACCESS_KEY_ID` /
  `R2_SECRET_ACCESS_KEY` / `R2_BUCKET` (required by `rebuild`).

## hive-gen model stages

The three automated LLM stages inside `hive.gen` emit a `DeprecationWarning`:

- `python -m hive.gen.run` and `scripts/corpus/run_pipeline.sh`
- `hive.gen.run.generate_drafts`
- `hive.gen.taxonomy.propose_taxonomy`
- `hive.gen.assign.assign_docs` and `hive.gen.assign.classify_doc`
- `hive.gen.card.distill_concept`

**What stays active:** The OKF card model, typed-link schema, `promote()`, `exact_index`, the
record reader, the System One contract, and every `hive cards` and `hive index` command
([hive-gen reference](reference/hive-gen.md)).

- **Key legacy settings (model stages only):** `CARD_CORPUS_ROOT`, `ATOMIC_SOURCE` (`local` or
  `r2`, which needs the `r2` extra), `ATOMIC_DIR` (required for `local`), `SLICE_AREA`,
  `R2_ENDPOINT` / `R2_ACCESS_KEY_ID` / `R2_SECRET_ACCESS_KEY` / `R2_BUCKET` / `R2_PREFIX` (required
  for `r2`), `TAXONOMY_MODEL`, `ASSIGN_MODEL`, `DISTILL_MODEL`, `MAX_CHARS` (`24000`),
  `BIFROST_TIMEOUT_S` (`300`).
