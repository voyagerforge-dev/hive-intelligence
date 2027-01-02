# Roadmap

This document states where Hive is, what maintainers work on next, and what Hive deliberately
leaves out. It is a living record, not a release schedule or a promise.

## Where Hive is

The engine ships at version `0.15.0`, including local ingest, API specification parsing, specialist
local ML splitting, `verify-cards` card-vs-source auditing, record serving, visual assets,
multi-turn deep evaluation, and Skills over MCP:

- **One package, one version:** Releases after `0.12.0` ship one PyPI package, `vf-hive`, with one
  `hive` command, from a pushed `v*` tag
  ([What is released](docs/architecture/engine-distribution.md#what-is-released)). Extras keep the
  parsers of one job out of the installs of the others.
  [`hive-reader`](tooling/hive-reader/README.md) ships as a self-hosted GPU container beside
  `docling-serve` so GPU libraries stay out of the Python wheels.
- **Local assistant ingest and exact records:** [`hive ingest`](docs/reference/hive-ingest.md)
  inventories every file in a ledger, excludes credential files, masks secrets, builds exact
  document, spreadsheet, diagram, and API records, maps gaps, proposes placements, plans
  hub-and-child card splits with optional local ML embeddings, and audits cards against cited
  source records with `verify-cards`.
- **Deterministic serving:** [`hive serve`](docs/reference/hive-serve.md) serves cards, records,
  database objects, visual assets, and the work ledger over REST and MCP with BM25F plus exact-ID
  search and zero LLM calls by default. `TOOL_PROFILE=retrieval` runs read-only without Postgres.
- **One write and review route:** The
  [Hive App connector](docs/reference/hive-app.md#file-notes-through-an-assistant) handles search,
  drafts, review, email digests, encrypted backups, and Git publication. `hive-prep` and `hive-gen`'s model
  stages are [deprecated](docs/deprecated.md); `hive-author` and `hive-zendesk` are retired.
- **Optional semantic layer:** An off-by-default System One layer reorders deterministic read
  candidates behind a calibration gate ([Calibrating the semantic layer](docs/guides/calibrating-the-semantic-layer.md)).
- **Corpus kept apart:** This repository holds the engine only. A corpus lives in the operator's
  own storage: a Git repository, or a [corpus store](docs/reference/corpus-store.md)
  outside Git for generated files.
- **Corpus tools:** [`hive corpus`](docs/reference/hive-corpus.md) checks a corpus by its own
  policy, pins and installs the engine, and writes the assistant skills from the corpus's settings.

## Active directions

Each item states the problem it solves so a reader can verify when it is done.

### Calibrate the semantic layer thresholds

`SYSTEMONE_RELEVANCE_FLOOR`, `SYSTEMONE_SUFFICIENCY_FLOOR`, and `SYSTEMONE_CONFIDENCE_FLOOR` ship
as conservative placeholders. `python -m hive.serve.calibrate` measures the relevance floor, and
`hive ingest replay-calibrate` measures ingest decision floors. Measuring held-out in-domain floors
for Jev remains open work.

### Wire the consequential semantic seams

`sufficient` (evidence check) and `judge_consequential` (write advice) exist in code and tests but
are not wired into serving tools. Wiring them waits for calibrated thresholds.

### Remove deprecated packages in a later release

`hive-prep` and `hive-gen`'s deprecated model stages stay for existing consumers
([Deprecated packages](docs/deprecated.md)). `hive-prep` removal waits until `hive ingest` both
extracts legacy `.doc`, `.xls`, and `.ppt` files and replaces `hive-prep` in a scripted run without
an assistant session. The old `vf-hive-*` names had their last release at 0.13.0 and have left the
release set. Removal is complete when each package and its release entries are deleted in a future
release.

## Watched, not planned

Hive tracks these Model Context Protocol (MCP) features but does not build them. Each item names
the condition that would make it worth building. A met condition reopens the question in a pull
request; it does not approve the work. Hive keeps working for MCP clients that support none of them.

### MCP Tasks extension

The [Tasks extension](https://modelcontextprotocol.io/extensions/tasks/overview)
(`io.modelcontextprotocol/tasks`) lets a tool call return at once and finish later, while the
client polls for the result. No release of the official Python SDK, `mcp`, which Hive's MCP server
packages use, implements it ([python-sdk#2806](https://github.com/modelcontextprotocol/python-sdk/issues/2806)).
Hive does not need it yet. `hive serve` and the Hive App connector answer within one request. The
slow `hive ingest` tools run locally, and its document and spreadsheet extraction tools skip files
that already have a record, so repeating an interrupted call continues the job.

Revisit when both hold:

- A Hive MCP tool cannot finish within one request, and repeating an interrupted call cannot
  safely continue its job.
- A released `mcp` version implements the extension, and Hive's MCP server packages can depend
  on it.

### URL-mode elicitation

[URL-mode elicitation](https://modelcontextprotocol.io/specification/2026-07-28/client/elicitation)
sends a person to a web page outside the chat to finish a step, where form mode asks inside the
chat. It is part of the MCP `2026-07-28` core specification and `mcp` 2.x supports it, so Hive
waits on a need of its own, not on upstream readiness. The Hive App connector already uses form mode to confirm review decisions. Hive has no use
for URL mode today: the Hive App's web pages record no review decision, and Hive never acts on
another service under a person's own account. The specification forbids URL mode for a server's
own sign-in, so it is not a route for connector authorization.

Revisit when either holds:

- Hive adds a signed-in web page where a person confirms an action outside the chat, such as
  inspecting a sensitive card before approving it.
- Hive needs a person to link an account on another service, such as filing a change there under
  that person's own sign-in.

### File uploads and downloads

The [file uploads and downloads extension](https://github.com/modelcontextprotocol/experimental-ext-file-uploads)
(`io.modelcontextprotocol/files`) moves file bytes between a client and a tool outside the model's
context. It is an experimental draft with breaking changes expected, proposed as
[SEP-3635](https://github.com/modelcontextprotocol/modelcontextprotocol/pull/3635) but not
accepted, and no `mcp` release implements it. Hive has two later uses for it: attaching source
files to a note filed through the Hive App connector without passing them through the model, and
delivering a record too large for a tool result as a download. An upload route also needs a
custody rule first: where uploaded source files are kept and who can read them.

Revisit when all hold:

- The extension's specification enhancement proposal (SEP) is accepted.
- A released `mcp` version implements it.
- At least two widely used MCP clients support it outside a beta.

## Deliberately not planned

- **No vector index or embedding model at serving time:** Deterministic recall is the core design.
  If you want semantic search, embed the Markdown cards in your own index
  ([Using Hive alongside RAG](docs/concepts/why-hive-over-rag.md#using-hive-alongside-rag)).
- **No hosted or managed service:** You run the engine on your own infrastructure.
- **No corpus hosting:** Every corpus belongs in its operator's own storage.
- **No built-in answer generation:** Your assistant reasons; Hive supplies verified evidence.
- **No new distribution channels:** PyPI wheels over Trusted Publishing remain the single release
  channel ([Engine distribution](docs/architecture/engine-distribution.md)).

## How to change this document

Propose changes in a pull request and state what changed your mind. Keep every item checkable from
the repository. Mark dropped items explicitly rather than deleting them silently.
