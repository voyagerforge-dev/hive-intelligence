# Roadmap

This document states where Hive is, what maintainers work on next, and what Hive deliberately
leaves out. It is a living record, not a release schedule or a promise.

## Where Hive is

The engine ships at version `0.11.2`, including local ingest, API specification parsing, specialist
local ML splitting, `verify-cards` card-vs-source auditing, record serving, visual assets, and
multi-turn deep evaluation:

- **One engine, one version:** Nine PyPI packages ship together from a pushed `v*` tag
  ([What is released](docs/architecture/engine-distribution.md#what-is-released)), including
  `vf-hive-ingest` and `vf-hive-apispec` from `0.10.0`.
  [`hive-reader`](tooling/hive-reader/README.md) ships as a self-hosted GPU container beside
  `docling-serve` so GPU libraries stay out of the Python wheels.
- **Local assistant ingest and exact records:** [`hive-ingest`](docs/reference/hive-ingest.md)
  inventories every file in a ledger, excludes credential files, masks secrets, builds exact
  document, spreadsheet, diagram, and API records, maps gaps, proposes placements, plans
  hub-and-child card splits with optional local ML embeddings, and audits cards against cited
  source records with `verify-cards`.
- **Deterministic serving:** [`hive-serve`](docs/reference/hive-serve.md) serves cards, records,
  database objects, visual assets, and the work ledger over REST and MCP with BM25F plus exact-ID
  search and zero LLM calls by default. `TOOL_PROFILE=retrieval` runs read-only without Postgres.
- **One write and review route:** The
  [Hive App connector](docs/reference/hive-app.md#file-notes-through-an-assistant) handles drafts,
  review, email digests, encrypted backups, and Git publication. `hive-prep`, `hive-author`,
  `hive-zendesk`, and `hive-gen`'s model stages are [deprecated](docs/deprecated.md).
- **Optional semantic layer:** An off-by-default System One layer reorders deterministic read
  candidates behind a calibration gate ([Calibrating the semantic layer](docs/guides/calibrating-the-semantic-layer.md)).
- **Separate corpus repository:** This repository holds the engine only.

## Active directions

Each item states the problem it solves so a reader can verify when it is done.

### Generalise the skills vocabulary

Four skills under `skills/` still contain domain-specific product names in their descriptions.
Making the vocabulary configurable so new deployments do not fork `skills/` is open work. See
[skills/README.md](skills/README.md).

### Calibrate the semantic layer thresholds

`SYSTEMONE_RELEVANCE_FLOOR`, `SYSTEMONE_SUFFICIENCY_FLOOR`, and `SYSTEMONE_CONFIDENCE_FLOOR` ship
as conservative placeholders. `python -m hiveserve.calibrate` measures the relevance floor, and
`hiveingest replay-calibrate` measures ingest decision floors. Measuring held-out in-domain floors
for Jev remains open work.

### Wire the consequential semantic seams

`sufficient` (evidence check) and `judge_consequential` (write advice) exist in code and tests but
are not wired into serving tools. Wiring them waits for calibrated thresholds.

### Remove deprecated packages in a later release

`hive-prep`, `hive-author`, `hive-zendesk`, and `hive-gen`'s deprecated model stages stay in the
release set for existing consumers ([Deprecated packages](docs/deprecated.md)). `hive-prep`
removal waits until `hive-ingest` both extracts legacy `.doc`, `.xls`, and `.ppt` files and
replaces `hive-prep` in a scripted run without an assistant session. Removal is complete when
each package and its release entries are deleted in a future release.

## Deliberately not planned

- **No vector index or embedding model at serving time:** Deterministic recall is the core design.
  If you want semantic search, embed the Markdown cards in your own index
  ([Using Hive alongside RAG](docs/concepts/why-hive-over-rag.md#using-hive-alongside-rag)).
- **No hosted or managed service:** You run the engine on your own infrastructure.
- **No corpus hosting:** Every corpus belongs in its operator's repository.
- **No built-in answer generation:** Your assistant reasons; Hive supplies verified evidence.
- **No new distribution channels:** PyPI wheels over Trusted Publishing remain the single release
  channel ([Engine distribution](docs/architecture/engine-distribution.md)).

## How to change this document

Propose changes in a pull request and state what changed your mind. Keep every item checkable from
the repository. Mark dropped items explicitly rather than deleting them silently.
