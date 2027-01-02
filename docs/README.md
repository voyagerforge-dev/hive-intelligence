# Documentation

Start with the path that matches your goal. Each page owns one topic and links to the rest rather
than repeating them.

## Pick your path

### 1. Evaluate Hive (5 minutes)

1. [README](../README.md) - Positioning, package overview, and 60-second zero-Docker demo.
2. [Why Hive over traditional RAG](concepts/why-hive-over-rag.md) - Where RAG fails, how Hive
   differs, and how to use Hive in front of an existing RAG index.
3. [How Hive works](concepts/how-hive-works.md) - Seed vs Grow runs, the no-LLM boundary, two
   serving doors, two stores, and the product-deployment boundary.
4. [Cards](concepts/cards.md) - The OKF card format, five card types, facets, seven typed link
   kinds, visual assets, and card-size discipline.

### 2. Build and operate a corpus

1. [Getting started](guides/getting-started.md) - Try `TOOL_PROFILE=retrieval` without Docker,
   then add Postgres, connect MCP, and inspect a correction overlay.
2. [Building a corpus](guides/building-a-corpus.md) - Run a Seed run and Grow runs with
   `hive ingest`, `hive-reader`, `plan-splits`, `hive cards citation-lint`, schema/API parsers, and
   Hive App review.
3. [Serving cards](guides/serving-cards.md) - Deploy `hive serve` with `CONCEPTS_DIR`,
   `RECORDS_DIR`, `ASSETS_DIR`, client isolation, trust boundaries, and Prometheus alerts.
4. [Evaluating a corpus](guides/evaluating-a-corpus.md) - Measure retrieval with single-turn
   `run_eval` and multi-turn raw-source `hive eval-deep`.
5. [Calibrating the semantic layer](guides/calibrating-the-semantic-layer.md) - Record and replay
   judgments with `hive.serve.calibrate` before enabling a System One model.

### 3. Look up CLI, MCP, and configuration

- [Configuration](reference/configuration.md) - Environment variables for each job and the
  corpus-path rules.
- [hive corpus](reference/hive-corpus.md) - The corpus manifest and policy, card checks, the engine
  pin, and skills written from a corpus's settings.
- [hive ingest](reference/hive-ingest.md) - CLI subcommands, MCP tools, safety rules, escalation
  ladder, plus `hive apispec` and `hive dbparse`.
- [Corpus store](reference/corpus-store.md) - Generated files outside Git, and dated snapshots with
  `hive store`.
- [hive-reader](../tooling/hive-reader/README.md) - Self-hosted GPU container for document and
  picture reading.
- [hive serve](reference/hive-serve.md) - REST routes, MCP tools, resolver rules, records, visual
  assets, search, and System One contract.
- [hive app](reference/hive-app.md) - Web UI, CLI commands, OAuth MCP connector, review workflow,
  and encrypted backups.
- [hive learn](reference/hive-learn.md) - Training courses made from cards: the format, the checks,
  what a changed card pauses and how people study them in Hive App.
- [Request recipes](reference/request-recipes.md) - The recipe folder, the request tools, and
  `hive recipes check`.
- [hive-gen](reference/hive-gen.md) - The `hive cards` and `hive index` commands, card and link
  validation, and `exact_index`.
- [Deprecated packages](deprecated.md) - The old `vf-hive-*` names, and replacements for
  `hive-prep`, `hive-author`, `hive-zendesk`, and the deprecated `hive-gen` model stages.

### 4. Maintain and contribute

- [Engine distribution](architecture/engine-distribution.md) - One engine at one version, PyPI
  Trusted Publishing, and consumer pinning.
- [Diagram style](reference/diagram-style.md) - Mermaid house style, width rules, and checker
  scripts.
- [Skills](../skills/README.md) - Assistant procedures that sit on top of `hive serve` and
  `hive app`.

## OKF and Hive

**OKF** (Open Knowledge Format) is the plain Markdown and YAML card format. **Hive** is the engine
that builds, validates, reviews, and serves OKF cards and exact source records. Cards stay plain
files in Git and remain readable without Hive.

## How to read the diagrams

Every Mermaid diagram follows one visual grammar ([Diagram style](reference/diagram-style.md)).
Unclassed boxes are deterministic code.

| Role | Shape and colour | Meaning |
|---|---|---|
| Deterministic code | Cream rectangle | Runs in code with no model call |
| Human gate | Amber hexagon | A person approves or decides here |
| Model | Dashed lilac rectangle | Optional or ingest-time model call |
| Store | Slate cylinder | Files in Git, object storage, or Postgres |
| Trust boundary | Terracotta box (thick border) | Auth proxy, connector gate, or hard refusal |
| Person or agent | Grey stadium | Human operator, reviewer, or assistant |

Solid arrows (`-->`) are deterministic code paths. Dotted arrows (`-.->`) are optional or
key-gated paths. Thick arrows (`==>`) are writes that passed human review.
