# Hive Intelligence

Hive turns source documents, database schemas and API specifications into small, human-reviewed
Markdown cards and exact source records kept in Git, and serves them to any MCP or REST client
using deterministic code: no vector index, no embeddings and no model call at serving time by
default.

## Install

```bash
pip install "vf-hive[serve]"   # the search server
pip install "vf-hive[app]"     # the web app that files, reviews and publishes cards
pip install "vf-hive[ingest]"  # local ingest of a folder of documents
pip install vf-hive            # the card tools, the index and API specifications
```

Other extras: `dbparse` (database schemas), `local-docling` and `local-ml` (local models for
ingest) and `r2` (a source tree held in R2, read only by the deprecated model stages).

## Use

One command runs every job:

```bash
hive serve --http
hive app serve
hive ingest --help
hive index generate <concepts_dir>
hive cards citation-lint <concepts_dir>
hive apispec --help
hive dbparse --help
hive store --help
```

## Documentation

- [Getting started](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/guides/getting-started.md)
- [Documentation map](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/README.md)
- [Source and issues](https://github.com/voyagerforge-dev/hive-intelligence)

Apache 2.0.
