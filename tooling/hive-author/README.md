# hive-author

> **Deprecated.** `hive-author` (`vf-hive-author`) is deprecated and planned for removal in a
> later release. It remains in the published engine group for existing consumers; new setups
> should omit it. The only supported write route is the
> [Hive App connector](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/reference/hive-app.md#file-notes-through-an-assistant):
> assistants file drafts, corrections and contributions through it, and reviewers approve them.
> Starting `hiveauthor` emits a `DeprecationWarning`. The instructions below are for existing
> consumers.

The write door. Files corrections and memory promotions as reviewable issues, so `hive-serve` holds no credential that can change the corpus.

[![PyPI](https://img.shields.io/pypi/v/vf-hive-author.svg)](https://pypi.org/project/vf-hive-author/)
[![Licence: Apache 2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/LICENSE)

Part of [Hive Intelligence](https://github.com/voyagerforge-dev/hive-intelligence), built as
something different from traditional RAG - simple to understand, operate and create, usable with AI
subscriptions without having to pay for API costs, and based on the
[OKF card format](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/concepts/cards.md).
Hive Intelligence turns a body of documentation into reviewed, git-versioned concept cards and exact
records and serves them to any MCP or REST client - no vector index, no embeddings, and no model call
at serving time by default.

**Full documentation: [docs/deprecated.md#hive-author](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/deprecated.md#hive-author)**, which covers the command
surface, configuration, behaviour and the things that catch people out.

## Install

```bash
pip install vf-hive-author
```

It is a **service**, not a library: nothing imports it. A deployment installs it at the same
version as the rest of the engine and runs the `hiveauthor` console script it puts on the path.
The container image built by `tooling/hive-author/deploy/Dockerfile` still installs from a
checkout instead, and stays that way until the deployment switches to the pin. See
[distributing the engine](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/architecture/engine-distribution.md).

## From source

```bash
cd tooling/hive-author
uv sync --extra dev     # install
uv run pytest -q        # test
uv run hiveauthor
```

This file is deliberately short. Everything else lives in the reference doc, so there is one
place to keep current rather than two that drift apart.
