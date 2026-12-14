# Roadmap

Where Hive is, where it is going, and what it is deliberately not doing. This is a living
document: it is updated by maintainers as work lands and as the world answers back. It is
**not** a promise - an item here means the maintainers want it and believe it is the right next
step, not that there is a date on it.

## Where Hive is

The latest released tag is `0.9.0`. The complete deterministic core for the upcoming `0.10.0`
release is merged on `main`:

- **One engine, one version, plus a self-hosted reader**:
  [the released distributions](docs/architecture/engine-distribution.md#what-is-released) publish
  to PyPI from pushed `v*` tags only. Nine PyPI packages live under `tooling/` and ship together.
  The standalone GPU container service [`hive-reader`](docs/reference/hive-reader.md) lives under
  `tooling/hive-reader/` so self-hosted deployments stay self-contained without pulling GPU wheels
  into Python packages.
- **Seed runs, grow runs, and zero pre-writing LLM**: [`hive-ingest`](docs/reference/hive-ingest.md)
  separates first-time **seed runs** from incremental **grow runs** and enforces a
  no-LLM-before-card-writing boundary. With `--reader-url`, local `hive-reader` runs Docling, CLIP
  picture triage, PP-DocLayoutV3 layout detection, and PaddleOCR-VL-1.6 table grids and screenshot
  `Spotting:` locally. Standing rules, keep-only boilerplate, exact Jev model calibration
  (`replay-calibrate`), and decision-record reuse (`build-reference`) settle routine choices.
  Unsure placements defer with secret-masked card bodies, so the LLM writes cards only.
- **Deterministic ingest guards and MySQL catalog imports**: `hive-ingest` flags near-duplicates
  with 64-bit SimHash and exact Jaccard similarity, and extracts pinned `.json` files. It also
  cleans browser-PDF code gutters and spaced identifiers, and reports `unplaced_documents` and
  `placement_complete`. [`hive-dbparse`](docs/reference/hive-dbparse.md) parses Oracle/DB2 DDL
  trees and MySQL `information_schema.COLUMNS` `.xlsx` workbooks (`--info-schema`). `hive-ingest`
  routes unencrypted catalog workbooks to `dbobject` automatically.
- **7-kind light ontology, 40 KB card discipline, and source fan-in cap**:
  [cards](docs/concepts/cards.md) use a closed 7-kind `links:` vocabulary (`stored_in`,
  `exposed_by`, `configured_by`, `diagnosed_by`, `contradicts`, `part_of`, `needs`).
  `hiveingest build-links` proposes cross-tier links deterministically. `resolve` ranks outgoing
  links against the query and excludes link source quotes from `max_chars`. Concept cards follow a
  40 KB size discipline and a soft cap of 6 substantive source documents. `hiveingest plan-splits`
  builds zero-ML TF-IDF Ward hub-and-child split plans behind a pluggable `Embedder` seam (zero
  embeddings persisted), and `hivegen-citation-lint` warns above 8 substantive documents.
- **Two-tier serving for records and visual assets**: [`hive-serve`](docs/reference/hive-serve.md)
  keeps `get_card` text-only. It appends bounded `Available source records` (at most 2,500 bytes
  and 12 records) and `Available visual assets` notices. `get_record` returns whole
  documents up to 16 KB inline in one call (`mode="auto"`). It also fetches `sections=[...]` and
  renders compact Markdown or key-value tables with row anchor IDs. `get_asset` serves verified
  images (up to 3.75 MiB) on demand from external `ASSETS_DIR` outside git. It enforces
  fail-closed `held-back.txt` deny lists, magic-byte MIME checks, and strict client scope
  isolation.
- **Exact-identifier recall and card-scoped record search**: shared
  `hivegen.exact_index.ExactIdentifierIndex` adds exact identifier lookup to both `find_concepts`
  and `find_records`. `find_concepts` combines BM25F with cited-record identifier propagation from
  the unified newest-version manifest. `find_records` supports `card_id` scoping, full table
  key-value indexing, and TTL-debounced `stat()` caching.
- **Multi-turn raw-source evaluation**: [`hiveserve eval-deep`](docs/guides/evaluating-a-corpus.md)
  runs multi-turn conversations over live in-process retrieval tools and grades answers directly
  against raw source records. It enforces strict default `CLIENTS_DIR` isolation, a hard
  `--max-spend` breaker, Anthropic prompt caching, and `card_vs_raw_source_gaps` scorecards.
- **One supported write and review route**: the
  [Hive App connector](docs/reference/hive-app.md#file-notes-through-an-assistant) handles drafts,
  review, email digests, encrypted backups, and publication. `hive-prep`, `hive-author`,
  `hive-zendesk`, and `hive-gen`'s model stages (taxonomy, assignment, distillation) are
  deprecated.
- **Optional System One semantic layer**: off by default behind `TYPESAFE_API_KEY`, with a
  built-in compatibility posture for `jev-1.13.0` and a calibration gate for other model ids. It
  reorders a deterministic candidate union on reads, refuses client-scoped text structurally, and
  fails open.
- **Separate corpus repository**: this repository holds the engine only.

## Active directions

These are the pieces the maintainers are working on or intend to work on next. Each is stated as
the problem it solves, so a reader can tell when it is done.

### Planned `0.11.0`: local specialist ML layer (ingest-only)

The `0.10.0` deterministic core ships zero local neural embeddings or NLI models. The planned
`0.11.0` milestone adds two optional, strictly ingest-time local models without adding embeddings
or models to serving:

- **Ingest-only dense clustering (`BAAI/bge-small-en-v1.5`)**: runs inside `hive-reader` and plugs
  into `hiveingest.placement.split.Embedder` to improve sub-concept clustering when splitting dense
  cards. Transient vectors stay in RAM only and are never written to disk or served. CPU-only
  deployments keep the zero-ML `tfidf_ward` splitter.
- **Local card verification gate (`hive-ingest verify-cards`)**: checks drafted cards against raw
  source records using `DeBERTa-v3` on GPU (`hive-reader`) or `DeBERTa-v3-xsmall` int8 ONNX on CPU.
  It pairs NLI checks with deterministic exact-identifier existence checks. Done when
  `verify-cards` blocks card writes on exact-identifier failures and high-confidence NLI
  contradictions while flagging dropped caveats for writer review, with zero change to serving.

### Generalise the skills' vocabulary

The skills under `skills/` are worked examples written for the support practice Hive was first
built for: the procedures are general, the nouns are not. Making the vocabulary configurable (or
moving the worked examples out and the general procedure in) so a new deployment does not have to
fork the directory is open work - see [skills/README.md](skills/README.md).

### Calibrate the semantic layer's thresholds

The System One thresholds ship as conservative placeholders. Calibrating them on held-out,
in-domain data - and publishing the methodology so another operator can do the same - is what
turns the layer from a measured option into a documented one. The methodology for the relevance
floor now ships as `python -m hiveserve.calibrate` (see
[calibrating the semantic layer](docs/guides/calibrating-the-semantic-layer.md)). Jev
(`jev-1.13.0`) carries the built-in compatibility posture, not a calibration: no System One
model's retrieval quality or relevance floor has been calibrated yet. The harness has measured a
floor only for a local stand-in model on public data (SciFact), which says nothing about Jev. What
remains is running it with Jev on held-out in-domain questions, and the same for the sufficiency
and confidence floors. Related, and gated on it:

### Wire the consequential seams

`sufficient` (evidence check) and `judge_consequential` (write advice) are implemented and tested
but not yet called by any serving tool; no live write is gated by the semantic layer today.
Wiring them into the serving tools is a later phase, once the thresholds are calibrated.

### Remove `hive-zendesk` in a later release

See the [deprecation and replacement workflow](docs/reference/hive-zendesk.md).
Done when `tooling/hive-zendesk` and its entries in `tools/released-packages.sh`,
`.github/workflows/release.yml`, and `tools/smoke-installed.py` are removed in a subsequent release.

### Remove `hive-author` in a later release

`hive-author` is deprecated. The only supported write route is the
[Hive App connector](docs/reference/hive-app.md#file-notes-through-an-assistant): assistants file
drafts, corrections and contributions through it, and reviewers approve them. See the
[deprecation notice](docs/reference/hive-author.md).
Done when `tooling/hive-author` and its entries in `tools/released-packages.sh`,
`.github/workflows/release.yml`, and `tools/smoke-installed.py` are removed in a subsequent release.

### Remove `hive-prep` in a later release

`hive-prep` is deprecated in favour of
[`hive-ingest`](docs/reference/hive-ingest.md#use-it-from-an-assistant). See the
[deprecation notice](docs/reference/hive-prep.md). `hive-ingest` does not yet extract legacy `.doc`, `.xls`
and `.ppt` files and replaces no `hive-prep` command in a scripted run, so removal waits for both.
Done when `tooling/hive-prep` and its entries in `tools/released-packages.sh`,
`.github/workflows/release.yml`, and `tools/smoke-installed.py` are removed in a subsequent release.

### Remove `hive-gen`'s model stages in a later release

Taxonomy, assignment and distillation are deprecated: ingest goes through
[`hive-ingest` on the assistant route](docs/reference/hive-ingest.md#use-it-from-an-assistant) and
publishes through the [Hive App connector](docs/reference/hive-app.md#file-notes-through-an-assistant).
Done when the [deprecated entry points](docs/reference/hive-gen.md#deprecated-model-stages) are
removed in a subsequent release, with the facet, conformance, citation-lint and index passes still
shipping.

### Make the quick start faster still

Getting from clone to a running server in about five minutes is documented; reducing the one
external moving part (a throwaway Postgres for the work ledger) would make first contact cheaper.
This is constrained by the serving trust boundary, where the ledger's absence is refused loudly on
purpose - the refusal is the feature.

## Deliberately not planned

Naming what the project is *not* doing stops the roadmap from drifting into a wish list:

- **No vector index and no embedding model at serving time.** Deterministic recall is the
  product's reason for existing; if a corpus warrants semantic retrieval, the corpus is plain
  markdown and the operator embeds it into their own index alongside Hive.
- **No hosted or managed service.** Hive is an engine you run yourself; the repository ships no
  deployment and the roadmap adds none.
- **No corpus hosting.** A corpus belongs to whoever curated it and lives in its own repository.
- **No built-in answer generation.** The agent is the reasoning loop; Hive decides what it may
  reason over.
- **No new distribution channels.** PyPI, wheels, Trusted Publishing - the publication path is a
  settled decision ([docs/architecture/engine-distribution.md](docs/architecture/engine-distribution.md)),
  and a further channel would have to earn its way past the reasons that one was chosen.

## How to change this document

It is an ordinary file with an ordinary review path: propose a change in a pull request and say
what changed your mind. The bar is that each line stays *checkable* - a reader can tell from the
repository alone whether the item is done, in progress, or dropped, and a dropped item gets a line
saying so rather than being silently deleted.