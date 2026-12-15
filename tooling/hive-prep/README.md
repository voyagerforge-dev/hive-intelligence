# hive-prep

> **Deprecated.** `hive-prep` (`vf-hive-prep`) is deprecated and planned for removal in a
> later release. It remains in the published engine group for existing consumers; new setups
> should use [`hive-ingest`](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/reference/hive-ingest.md).
> `hive-ingest` does not yet extract legacy `.doc`, `.xls` and `.ppt` files and replaces no `hive-prep` command in a scripted
> run without an assistant session; keep using `hive-prep` for those. Starting `hiveprep` emits a
> `DeprecationWarning`. The instructions below are for existing
> consumers.

Raw documents to atomic markdown.

[![PyPI](https://img.shields.io/pypi/v/vf-hive-prep.svg)](https://pypi.org/project/vf-hive-prep/)
[![Licence: Apache 2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/LICENSE)

Part of [Hive Intelligence](https://github.com/voyagerforge-dev/hive-intelligence), built as
something different from traditional RAG - simple to understand, operate and create, usable with AI
subscriptions without having to pay for API costs, and based on the
[OKF card format](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/concepts/cards.md).
Hive Intelligence turns a body of documentation into reviewed, git-versioned concept cards and exact
records and serves them to any MCP or REST client - no vector index, no embeddings, and no model call
at serving time by default.

**Full documentation: [docs/deprecated.md#hive-prep](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/deprecated.md#hive-prep)**, which covers the command
surface, configuration, behaviour and the things that catch people out.

## Install

```bash
pip install vf-hive-prep
hiveprep --help
```

## From source

```bash
cd tooling/hive-prep
uv sync --extra dev     # install
uv run pytest -q        # test
uv run hiveprep --help
```

This file is deliberately short. Everything else lives in the reference doc, so there is one
place to keep current rather than two that drift apart.
