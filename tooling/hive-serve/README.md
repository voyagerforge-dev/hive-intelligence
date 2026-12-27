# hive-serve

Serves cards and exact source records over REST (shared cards) and MCP (18 tools, including
`find_records`, `get_record`, `get_asset`, `find_db_objects` and a per-person work ledger). Calls
no model by default; an optional key-gated System One semantic layer (`vf-hive-serve[semantic]`)
can reorder retrieval candidates.

[![PyPI](https://img.shields.io/pypi/v/vf-hive-serve.svg)](https://pypi.org/project/vf-hive-serve/)
[![Licence: Apache 2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/LICENSE)

Part of [Hive Intelligence](https://github.com/voyagerforge-dev/hive-intelligence), built as
something different from traditional RAG - simple to understand, operate and create, usable with AI
subscriptions without having to pay for API costs, and based on the
[OKF card format](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/concepts/cards.md).
Hive Intelligence turns a body of documentation into reviewed, git-versioned concept cards and exact
records and serves them to any MCP or REST client - no vector index, no embeddings, and no model call
at serving time by default.

**Full documentation: [docs/reference/hive-serve.md](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/reference/hive-serve.md)**, which covers the command
surface, configuration, behaviour and the things that catch people out.

## Install

```bash
pip install vf-hive-serve
hiveserve serve --help
```

`hiveserve serve` needs a corpus (`CONCEPTS_DIR`) and, under its default `full` tool profile, a
Postgres ledger (`LEDGER_DSN`), and refuses to start without them (`TOOL_PROFILE=retrieval` serves
the eight read-only retrieval tools with no ledger; set `RECORDS_DIR` for shared records,
`ASSETS_DIR` for external visual assets, and `CLIENTS_DIR` for client cards and records). [Getting started](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/guides/getting-started.md)
walks the whole thing from a clean checkout in about five minutes.

## From source

```bash
cd tooling/hive-serve
uv sync --extra dev     # install
uv run pytest -q        # test
uv run hiveserve serve --http
```

This file is deliberately short. Everything else lives in the reference doc, so there is one
place to keep current rather than two that drift apart.
