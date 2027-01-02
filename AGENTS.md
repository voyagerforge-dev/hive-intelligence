# Project agent memory

This file is the project's committed home for project-intrinsic agent knowledge: build, test, release, architecture, and sharp-edge notes that should travel with the code.

## What this repository is

The Hive **engine** only. The corpus (cards, taxonomies, eval sets, corpus profile) has lived in a
separate repository since the 2026-08-11 split, and consumers pin this one at a version - see
"Releasing it" for what a version means here and where it is recorded. Nothing here should read
or write a corpus path it was not given.

**A corpus path that is unset, empty, or not a directory must refuse with a message naming the
setting.** Never resolve it to something plausible instead. Deriving one by walking up from
`__file__` is the loudest version of that mistake - the arithmetic used to stay inside one tree and
now lands in this repository, where no cards or taxonomies exist - but empty and set-but-wrong fail
the same silent way, and more often. `Path("")` is `Path(".")`, which exists, so an unset setting
that reaches pathlib scans the working directory and answers out of this repository; a glob over a
directory that is not there yields nothing and raises nothing. Where a value is legitimately
optional (`CLIENTS_DIR` disables client memory), empty must mean *off* at the shared boundary, not
*the working directory*.

Corpus locations are settings (`CARD_CORPUS_ROOT` for hive-gen's card corpus output,
`CONCEPTS_DIR`, `CLIENTS_DIR`, `RECORDS_DIR`, `EVAL_DIR`, `CORPUS_DIR`), validated at the point of use, and an
emptiness check must count what the consumer counts. hive-prep's `CORPUS_ROOT` is the exception and not a
counter-example: nothing validates it because no command reads it for the raw tree, which comes from
the curation plan or the command argument. It is a corpus-profile lookup hint, read from the
environment, so it must be **exported** to have any effect at all. See
[docs/reference/configuration.md](docs/reference/configuration.md), section "Where the corpus is".
`__file__` arithmetic is still right for a package's own files. The folder check, the shared folder
names and bulk limits, path containment and the MCP helpers are in `hive.core`: use them, and never
copy one into a job.

`CORPUS_STORE_DIR` names the optional store outside Git for generated files (`hive.core.store`):
unset leaves the generators' flags as they are, and set but empty or wrong refuses. A job that
generates corpus data takes its output folder from `hive.core.store.output_folder`.

The same rule covers `examples/*.env.example`: no absolute path under anyone's home directory. Those files
are what a new operator copies, and a dead path there is invisible until it produces nothing.

Before changing client handling, read [the serving trust boundary](docs/guides/serving-cards.md#identity-and-what-it-is-not)
and [the retrieval scope contract](docs/reference/hive-serve.md#the-resolver). Do not turn
caller-selected context into identity-bound authorization.

## Working on it

The engine is one distribution, `vf-hive`: code in `src/hive/`, tests in `tests/<job>/`, one
`pyproject.toml` and one `uv.lock` at the root, and one command, `hive` (`src/hive/cli.py`). Run
`uv sync --extra dev && uv run pytest` at the root. A heavy dependency goes in its job's extra, and
only that job imports it, so a search server never installs the ingest parsers.

Two projects stay apart. `tooling/hive-prep` is a workspace member with its own `pyproject.toml`
(deprecated; its PDF library is AGPL). `tooling/hive-reader` is a container service that ships as a
Docker image and not as a wheel (no `[project]` table; tests install `requirements-test.txt`,
settings are in `hive_reader/settings.py`).

Where a job has settings, its `config.py` is the authority and `examples/` holds what an operator
copies. `hive dbparse`, `hive apispec`, `hive ingest`, `hive learn`, `hive store` and `hive recipes`
have neither: they are configured on the command line and `CORPUS_STORE_DIR` (`hive ingest` also reads
its Jev key from `HIVE_INGEST_TYPESAFE_API_KEY` only).

The optional semantic layer speaks one model-neutral System One judgment contract, shared by
`hive.gen`, `hive.serve` and `hive.ingest`: `src/hive/gen/systemone.py` (questions, `parse_response`,
`HttpSystemOne`, `model_has_calibration_posture`). `VALIDATED_MODEL_ID` (`jev-1.13.0`) is the only
id with a built-in calibration posture; any other configured model id degrades to the labelled
deterministic fallback / abstains until the operator declares it in `SYSTEMONE_CALIBRATED_MODELS`
after calibrating the thresholds. The `SYSTEMONE_*` settings keep their documented `JEV_*`
env names as pydantic `validation_alias`es, so an old `.env` still reads; the wire `ranking` label
`"jev"` is also kept. See `docs/reference/configuration.md` and the semantic layer section of
`docs/reference/hive-serve.md`. A read's relevance judgments go in one byte-bounded request, and
`parse_response(raw, questions)` treats any answer set that is not exactly the questions asked as
malformed - a test fake must answer every id it is given, or the read degrades. Claim no retrieval
quality for any model without a `calibrated_gain` verdict from `python -m hive.serve.calibrate`
([the guide](docs/guides/calibrating-the-semantic-layer.md)).

CI (`.github/workflows/ci.yml`) runs `ruff check .`, `mypy` and `pytest` for the projects selected
by `tools/ci_detect_services.py`: `.`, `tooling/hive-prep` and `tooling/hive-reader`. Changes under
`src/`, `tests/`, `scripts/`, `deploy/` or `examples/` select `.`; a root
`pyproject.toml`, the workflow, or another CI-relevant input outside a project selects every
project. Docs-only PRs still run the cheap `docs-check` job (`tools/check-docs.py`: links, version
pins, released set, metadata, Mermaid structure); only `ci-ok` is required. It runs again on every
push to `main`, where it never filters by changed paths - that run is what the README's CI badge
reports, so it has to mean the whole engine is green. Type checking is opt-in per project (the
workflow greps `pyproject.toml` for mypy) and all three declare `[tool.mypy]`; a project added
without it is skipped with a `::warning::`, not silently. CI installs both linters at the job level:
ruff pinned to `>=0.16,<0.17` while the `dev` extra floors at `>=0.7`, and `mypy` unpinned
(`>=1.10`), which the `dev` extra does not have. Install the CI ranges before claiming green.

CI runs `mypy` against the **source directory**, not the root: `mypy src`, never `mypy .`, which
reports errors in `tests/` and `scripts/` that CI never sees.

The distribution is `vf-hive` while the package it installs is `hive`, so anything that reads
installed metadata must be told the **distribution** name. `click.version_option()` looks it up
under the *module*, and in an editable install nothing maps `hiveprep` back to `vf-hive-prep`, so
`hiveprep --version` raised `RuntimeError`. A `CliRunner` test exercises the same lookup; what it
cannot vouch for is the installed console script, which is what ships, so test `--version` by
running it.

The ledger tests start a real Postgres container (docker or podman) and deliberately fail rather
than skip when they cannot; the app's backup drill also needs `pg_dump` and `pg_restore` 18 on
`PATH`. `hive serve` itself also refuses to start without
`LEDGER_DSN` on either transport, so any doc or script that runs it needs a database - unless it
sets `TOOL_PROFILE=retrieval`, which registers no ledger tool and opens no ledger connection.

Every Mermaid block in the docs starts with the canonical style header (`tools/mermaid-header.yaml`)
and every flowchart carries the five role `classDef` lines; `tools/check-docs.py` refuses anything
else and `tools/restyle-diagrams.py` writes both, idempotently, so author the diagram and not the
boilerplate. `tools/render-diagrams.py` (Node plus a Chromium; point `PUPPETEER_EXECUTABLE_PATH`
at one) is the render pass `docs-check` runs: it fails a block that does not parse or renders wider
than 1100px. The sharp edges, all recorded in [docs/reference/diagram-style.md](docs/reference/diagram-style.md):
`themeVariables` are silently ignored unless the header also says `theme: base`; a hand-drawn block
renders differently every time without `handDrawnSeed`; and a `subgraph` inside a hand-drawn block
stripes every node in it on a dark page, so territories are drawn in the classic look.

## Releasing it

A release is **one version** across `vf-hive` and `vf-hive-prep`. `tools/released-packages.sh` is
the ONE place the released set and each folder are stated; everything on the release path derives
from it.
`tools/set-release-version.sh` writes the version to every released `pyproject.toml`, every
`vf-hive...==` pin and the root `uv.lock`. `tools/build-release.sh` refuses a set that disagrees
with itself, a lockfile still on the previous version, or a wheel whose own metadata is wrong, and
`tools/verify-clean-install.sh` installs and runs the built artefacts in a container holding no
credential of ours, including a `vf-hive[serve]` install that must hold no other job's parsers. Run
all three before believing a release works; a build nobody installed elsewhere is the failure this
path exists to end.

**What ships is the package directory and nothing beside it.** The `vf-hive` wheel is built from
`packages = ["src/hive"]`, so a file outside `src/hive` reaches no consumer at any version. Code a
consumer is meant to RUN belongs there, exposed as a `hive` subcommand;
`tests/cli/test_wheel.py` is how to prove it, and why it asserts against a built wheel rather than
the checkout.

Adding a distribution to the released set takes **two** edits and the second is the one that
matters: `tools/released-packages.sh` gets it built, installed and version-checked everywhere,
but a step in `tools/smoke-installed.py` has to EXERCISE it or that run ends `SMOKE INCOMPLETE`
and the install job the publish depends on fails. A publish job and a
`trusted-publisher-check` entry in `release.yml` are not derived either, and a name PyPI has no
publisher for earns a 403 on a tag whose version is already spent.

Publication is **PyPI, wheels only, Trusted Publishing, no token anywhere**, and it happens ONLY
from a pushed `v*` tag. It is irreversible - PyPI refuses a re-upload and a yank does not un-copy
what mirrors took - so audit what is inside the wheels before tagging, not after, and re-check
the names are still free immediately before. A new distribution name additionally needs a pending
publisher registered on PyPI first, in **its own GitHub environment**: a trusted publisher is
(owner, repository, workflow, environment), so distributions cannot share one, and only three may
be pending at a time. Whether PyPI still matches those four fields is answerable without
publishing anything - `gh workflow run release.yml --ref <branch> -f trusted_publisher_check=true`
exchanges one OIDC token per environment and reports the status - and that check has to stay in
`release.yml`, because the workflow file name is one of the four. For a name PyPI does not have
yet, a successful run also creates the PyPI project, which claims the name; the first run did so
for `vf-hive` before its 0.13.0 tag. A release can therefore
legitimately be partial; the workflow's `report` job fails the run and names what it could not
account for, and the gap is closed by a NEW version, never by re-running the tag.
[docs/architecture/engine-distribution.md](docs/architecture/engine-distribution.md) has all of
it, including why attaching artefacts to a GitHub release was not an option. That decision was
taken while this repository was private; it is now public, which does not change the release path
but does invalidate any statement that the source is not readable.

## Maintaining this file

Keep this file for knowledge useful to almost every future agent session in this project.
Do not repeat what the codebase already shows; point to the authoritative file or command instead.
Prefer rewriting or pruning existing entries over appending new ones.
When updating this file, preserve this bar for all agents and keep entries concise.
