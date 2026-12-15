# hive-apispec

API specifications to records. Deterministic, with no model involved.

[![PyPI](https://img.shields.io/pypi/v/vf-hive-apispec.svg)](https://pypi.org/project/vf-hive-apispec/)
[![Licence: Apache 2.0](https://img.shields.io/badge/licence-Apache--2.0-blue.svg)](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/LICENSE)

Part of [Hive Intelligence](https://github.com/voyagerforge-dev/hive-intelligence), built as
something different from traditional RAG - simple to understand, operate and create, usable with AI
subscriptions without having to pay for API costs, and based on the
[OKF card format](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/concepts/cards.md).
Hive Intelligence turns a body of documentation into reviewed, git-versioned concept cards and exact
records and serves them to any MCP or REST client - no vector index, no embeddings, and no model call
at serving time by default.

`hiveapispec` reads OpenAPI 3, JSON Schema, XSD, WSDL and Postman collections and environments. It
writes one `dbobject` record for each module, schema, callout and specification document, redacting
and masking secrets. A run fails when it cannot read an operation or a schema, or when a record
differs from its source.

**Full documentation: [docs/reference/hive-ingest.md#api-specifications](https://github.com/voyagerforge-dev/hive-intelligence/blob/main/docs/reference/hive-ingest.md#api-specifications)**, which covers the commands,
the output layout, the gate and the plug-in seam.

## Install

`vf-hive-apispec` reaches PyPI with its first release.

```bash
pip install vf-hive-apispec
hiveapispec --help
```

## From source

```bash
cd tooling/hive-apispec
uv sync --extra dev     # install
uv run pytest -q        # test
uv run hiveapispec --help
```

This file is deliberately short. Everything else lives in the reference doc, so there is one
place to keep current rather than two that drift apart.
