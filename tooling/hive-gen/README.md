# hive-gen

> **Model stages deprecated.** Taxonomy, assignment and distillation, and the
> `python -m hivegen.run` pipeline that runs them, are deprecated and planned for removal in a
> later release. Ingest with [`hive-ingest` on the assistant route](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/reference/hive-ingest.md#use-it-from-an-assistant)
> and publish through the
> [Hive App connector](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/reference/hive-app.md#file-notes-through-an-assistant). The facet passes,
> conformance, the index, the card model and the other `hivegen-*` commands are not deprecated.
> The [reference page](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/reference/hive-gen.md) lists the deprecated entry points.

OKF concept card model, facet, conformance, index and citation-lint passes; the model generation stages are deprecated.

[![PyPI](https://img.shields.io/pypi/v/vf-hive-gen.svg)](https://pypi.org/project/vf-hive-gen/)
[![Licence: Apache 2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/LICENSE)

Part of [Hive Intelligence](https://github.com/voyagerforge-dev/hive-intelligence), built as
something different from traditional RAG - simple to understand, operate and create, usable with AI
subscriptions without having to pay for API costs, and based on the
[OKF card format](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/concepts/cards.md).
Hive Intelligence turns a body of documentation into reviewed, git-versioned concept cards and exact
records and serves them to any MCP or REST client - no vector index, no embeddings, and no model call
at serving time by default.

**Full documentation: [docs/reference/hive-gen.md](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/reference/hive-gen.md)**, which covers the command
surface, configuration, behaviour and the things that catch people out.

## Install

```bash
pip install vf-hive-gen
hivegen-conformance-pass --help
hivegen-citation-lint --help
```

Installing puts the `hivegen-*` commands (conformance, the optional System One facet pass, index,
issue parsing, memory, correction and citation lint, conflict scoring and the PR gate) on the path;
the reference doc lists them.

## From source

```bash
cd tooling/hive-gen
uv sync --extra dev     # install
uv run pytest -q        # test
uv run hivegen-conformance-pass --help
```

This file is deliberately short. Everything else lives in the reference doc, so there is one
place to keep current rather than two that drift apart.
