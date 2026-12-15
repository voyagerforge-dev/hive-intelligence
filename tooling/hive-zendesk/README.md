# hive-zendesk

> **Deprecated.** See the
> [deprecation and replacement workflow](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/deprecated.md#hive-zendesk).
> The instructions below are for existing consumers.

Closed support tickets to client-scoped issue cards.

[![PyPI](https://img.shields.io/pypi/v/vf-hive-zendesk.svg)](https://pypi.org/project/vf-hive-zendesk/)
[![Licence: Apache 2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/LICENSE)

Part of [Hive Intelligence](https://github.com/voyagerforge-dev/hive-intelligence), built as
something different from traditional RAG - simple to understand, operate and create, usable with AI
subscriptions without having to pay for API costs, and based on the
[OKF card format](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/concepts/cards.md).
Hive Intelligence turns a body of documentation into reviewed, git-versioned concept cards and exact
records and serves them to any MCP or REST client - no vector index, no embeddings, and no model call
at serving time by default.

**Full documentation: [docs/deprecated.md#hive-zendesk](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/deprecated.md#hive-zendesk)**, which covers the command
surface, configuration, behaviour and the things that catch people out.

## Install

```bash
pip install vf-hive-zendesk
hivezendesk --help
```

## From source

```bash
cd tooling/hive-zendesk
uv sync --extra dev     # install
uv run pytest -q        # test
uv run hivezendesk --help
```

This file is deliberately short. Everything else lives in the reference doc, so there is one
place to keep current rather than two that drift apart.
