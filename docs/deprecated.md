# Deprecated packages

These packages and legacy model stages remain in the engine release set for existing consumers.
**Do not use them for new corpora or new deployments.** They are planned for removal in a later
release.

## Replacement map

| Deprecated component | Distribution | Replacement |
|---|---|---|
| [`hive-prep`](#hive-prep) | `vf-hive-prep` | [`hive-ingest`](reference/hive-ingest.md) (+ [`hive-reader`](../tooling/hive-reader/README.md)) |
| [`hive-author`](#hive-author) | `vf-hive-author` | [Hive App connector](reference/hive-app.md#file-notes-through-an-assistant) |
| [`hive-zendesk`](#hive-zendesk) and its issue journal | `vf-hive-zendesk` | File ongoing client notes as `memory` cards through [Hive App](reference/hive-app.md#file-notes-through-an-assistant); commit `issue` cards under `clients/<client>/issues/` directly in Git |
| [`hive-gen` model stages](#hive-gen-model-stages) | `vf-hive-gen` | [`hive-ingest`](reference/hive-ingest.md) + [Hive App](reference/hive-app.md#file-notes-through-an-assistant) |

## hive-prep

Scripted raw-document preparation (`scan`, `validate-plan`, `dedup-formats`, `dups`, `normalize`, `route`,
`transform`, `stamp`, `validate-atomic`).

- **Why deprecated:** Replaced by local assistant-driven [`hive-ingest`](reference/hive-ingest.md),
  which builds verbatim records, excludes credentials, masks secrets, and enforces a strict file
  ledger.
- **When it is still needed:** `hive-ingest` does not yet convert legacy `.doc`, `.xls`, and `.ppt`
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
submissions using a repository-scoped token.

- **Why deprecated:** Replaced by the
  [Hive App connector](reference/hive-app.md#file-notes-through-an-assistant), which provides
  OAuth sign-in, structured multi-level human review, undo holds, email digests, and managed
  publication.
- **Key legacy settings:** `FORGE_KIND` (`github` or `forgejo`, required), `FORGE_API` (required),
  `FORGE_REPO` (required), `FORGE_TOKEN` or `FORGE_TOKEN_FILE` (mutually exclusive, required),
  `HOST` (`127.0.0.1`), `PORT` (`8000`), `IDENTITY_HEADER` (`cf-access-authenticated-user-email`),
  `OKF_DEFAULT_OWNER` (`local-operator`).

## hive-zendesk

Support-ticket importer (`hivezendesk`) that fetched closed client tickets from a connector,
distilled `issue` cards under `clients/<client>/issues/`, and relinked them to shared concepts.
This workflow was also called the **issue journal** (formerly `docs/guides/issue-journal.md`).

- **Why deprecated:** Ongoing client notes are now filed as `memory` cards through the
  [Hive App connector](reference/hive-app.md#file-notes-through-an-assistant) and reviewed in
  Notes. Commit `issue` cards under `clients/<client>/issues/` directly in Git. Existing `issue`
  cards remain readable by `hive-serve`.
- **Key legacy settings:** `CONNECTOR_BASE` (required), `CONNECTOR_API_KEY`, `CORPUS_PROFILE`
  (exported, for `linking` section), `BIFROST_BASE`, `BIFROST_API_KEY`, `BIFROST_TEMPERATURE`,
  `DISTILL_MODEL` (required unless `--model` passed), `RERANK_MODEL` (`minimax/minimax-m3`),
  `DISTILL_MAX_TOKENS` (`4000`), `CONNECTOR_PAGE_CAP` (`3000`), `CAP_WARN_RATIO` (`0.95`),
  `RESHAPE_WORKERS` (`6`), `RESHAPE_BATCH_SIZE` (`5`), and `R2_ENDPOINT` / `R2_ACCESS_KEY_ID` /
  `R2_SECRET_ACCESS_KEY` / `R2_BUCKET` (required by `rebuild`).

## hive-gen model stages

The three automated LLM stages inside `hive-gen` emit a `DeprecationWarning`:

- `python -m hivegen.run` and `tooling/hive-gen/scripts/run_pipeline.sh`
- `hivegen.run.generate_drafts`
- `hivegen.taxonomy.propose_taxonomy`
- `hivegen.assign.assign_docs` and `hivegen.assign.classify_doc`
- `hivegen.card.distill_concept`

**What stays active in `hive-gen`:** The OKF card model, typed-link schema, `promote()`,
`exact_index`, record reader, System One contract, and all ten installed `hivegen-*` console
scripts ([hive-gen reference](reference/hive-gen.md)).

- **Key legacy settings (model stages only):** `CARD_CORPUS_ROOT`, `ATOMIC_SOURCE` (`local` or
  `r2`), `ATOMIC_DIR` (required for `local`), `SLICE_AREA`, `R2_ENDPOINT` / `R2_ACCESS_KEY_ID` /
  `R2_SECRET_ACCESS_KEY` / `R2_BUCKET` / `R2_PREFIX` (required for `r2`), `TAXONOMY_MODEL`,
  `ASSIGN_MODEL`, `DISTILL_MODEL`, `MAX_CHARS` (`24000`), `BIFROST_TIMEOUT_S` (`300`).
