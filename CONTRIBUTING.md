# Contributing to Hive

Thanks for looking. Hive is free software under [Apache 2.0](LICENSE), and patches from people
running it themselves are the ones that tend to find the real problems.

This repository is the **engine** only. It contains no corpus and no deployment, and both
omissions are load-bearing - [how Hive works](docs/concepts/how-hive-works.md#product-and-deployment-boundary) says why. If your
change makes the engine assume a corpus lives at a particular path, it is the wrong change.

[AGENTS.md](AGENTS.md) is the short, authoritative note on how this repository is built, tested and
released, and on the sharp edges (corpus paths, the ruff pin, the ledger tests). It is written for
whoever is next in the code, human or otherwise. Read it before a first pull request; this file
does not repeat it.

Participation here is governed by the [Code of Conduct](CODE_OF_CONDUCT.md).

## Opening an issue

Two forms, and GitHub will offer them:
[a bug report](.github/ISSUE_TEMPLATE/bug_report.yml) and
[a feature request](.github/ISSUE_TEMPLATE/feature_request.yml). Neither is mandatory - a blank
issue is still accepted - but they ask for the things that otherwise cost a round trip.

**Never open a public issue for a security problem**; [SECURITY.md](SECURITY.md) has the private
route. And please do not attach a corpus, customer data or a credential to any issue: describe the
shape instead, and the synthetic fixtures under `tooling/hive-serve/tests/fixtures/corpus/` are
usually enough to reproduce against.

## Getting set up

You need **Python 3.12 or newer**, [**uv**](https://docs.astral.sh/uv/), and - only for
`hive-serve`'s ledger tests - **docker or podman**.

Each package under `tooling/` is a separate distribution with its own venv and dependencies. There
is no root-level install. Work in the package you are changing:

```
cd tooling/hive-serve        # or any other package directory under tooling/
uv sync --extra dev
uv run pytest -q
```

Tests are colocated in `tests/` beside the package. For how settings are laid out per package, and
the rules a `.env.example` has to keep, see [AGENTS.md](AGENTS.md).

Some assertions depend on a live corpus, on its evaluation datasets, or on the GitHub
card-submission surface. Those skip with a stated reason when their subject is absent, and in this
repository they are expected to skip. `hive-serve`'s ledger tests are the exception: they start a
real Postgres container and **fail rather than skip** when they cannot, because a skipped ledger
test reports green. Point `HIVE_LEDGER_TEST_DSN` at an existing database if you would rather not
run a container. The `hive-app` suite also needs `pg_dump` and `pg_restore` on `PATH` for its
backup and restore drill. Use PostgreSQL 18 client tools for its default test container.

## Lint and types

```
pip install "ruff>=0.16,<0.17"   # the range CI uses
ruff check .                     # from the package directory
```

Install ruff from that range rather than from the package's `dev` extra, which floors much lower.
A newer minor of ruff turns on new default rules, so a version outside the pinned range can
disagree with CI in either direction and you will not find out until the pull request is open.

```
pip install "mypy>=1.10"         # the floor CI uses; it is not pinned
mypy hivegen                     # the PACKAGE directory, not `.`
```

Type checking is opt-in per package: CI runs `mypy` for a package that mentions it in its own
`pyproject.toml`, and warns loudly for one that does not. Every package under `tooling/` declares
`[tool.mypy]` today, so your change is type-checked whichever package it lands in. Point mypy at
the package directory (`mypy hivegen`), the way CI does: `mypy .` additionally reports errors in
`tests/` and `scripts/` that CI never sees. Each package supplies its own ruff and mypy
configuration in its `pyproject.toml`.

## What CI does to your pull request

[`.github/workflows/ci.yml`](.github/workflows/ci.yml) runs on **every** pull
request and reports a single aggregate check, `ci-ok`.
[`tools/ci_detect_services.py`](tools/ci_detect_services.py) selects the package matrix:

- A package-local `.py` file, `tests/` path, `pyproject.toml`, `Dockerfile` or `uv.lock` selects
  that package for lint, type checking and tests. Changes in several packages select their union.
- The CI workflow itself, or a CI-relevant input outside `tooling/`, selects **every** package.
- Docs-only changes select no packages. The workflow still runs and reports `ci-ok`.

You can inspect the selection locally without starting any jobs, from the repository root:

```sh
python3 tools/ci_detect_services.py tooling/hive-gen/uv.lock
python3 tools/ci_detect_services.py tools/check-docs.py
python3 tools/ci_detect_services.py CONTRIBUTING.md
python3 tools/ci_detect_services.py --all
```

The first command selects only `tooling/hive-gen`; the second and fourth select every package;
the third returns `[]`. The classifier also accepts changed paths on standard input.

The repository-surface checks run on every pull request
(`tools/check-docs.py`: relative links, version pins, the released set, issue-form
lists, Mermaid structure and house style, and per-package metadata), and `tools/render-diagrams.py`
then renders every diagram and fails one that breaks or exceeds the width rule.

The same workflow runs again on the merge commit, on every push to `main`, and that run is what the
CI badge at the top of the README reports. It never skips the matrix: a merge is a commit no pull
request tested, and a badge that goes green off an empty matrix says nothing. So a change that was
green on its pull request can still redden `main` - if that happens, it is a fix on a new pull
request, not a re-run.

[`release.yml`](.github/workflows/release.yml) also runs on pull requests that touch packaging
(`tooling/*/pyproject.toml`, `tools/**`, `LICENSE`, `NOTICE`), where it builds the wheels and
installs them somewhere clean. It never publishes anything from a pull request.

Please get CI green before asking for a look.

## What a good pull request looks like here

- **One concern.** A fix and a refactor in one branch is two reviews wearing a trenchcoat.
- **A test that fails without your change.** Especially for a bug: the test is the evidence that
  you found the real cause rather than a plausible one.
- **A commit message and description that say why**, not what. The diff already says what. This
  codebase comments the reason a thing is the way it is, and the history is expected to do the
  same.
- **No version bumps.** The released distributions ship as one engine at one version, and
  `tools/set-release-version.sh` writes it everywhere it is recorded. Changing a version by hand
  desynchronises the lockfiles and the build refuses it. Releases are a maintainer action, made
  from a pushed `v*` tag; see
  [docs/architecture/engine-distribution.md](docs/architecture/engine-distribution.md).
- **Documentation in the same pull request** when behaviour or a setting changes.
  [docs/reference/configuration.md](docs/reference/configuration.md) is where settings are
  described.
- **Diagrams follow [the diagram style guide](docs/reference/diagram-style.md)**, and the
  repository-surface check enforces it. `python3 tools/restyle-diagrams.py` writes the style header
  and the role classes for you; `python3 tools/render-diagrams.py` shows that the diagram renders
  and fits the width rule before CI does.

[The pull request template](.github/PULL_REQUEST_TEMPLATE.md) is this list as a checklist, and
GitHub fills it in for you.

Big changes go better as an issue first, describing the problem before the solution. That is a
suggestion, not a gate.

## Review

Hive is maintained by a small team who also implement it for customers (see
[GOVERNANCE.md](GOVERNANCE.md) for who may merge, cut a release and decide). There is no promised
review turnaround; pull requests are read, and a stale one is our fault rather than a verdict - a nudge
on the thread is welcome.

### Where does my change go?

```mermaid
---
config:
  theme: base
  fontFamily: "-apple-system, BlinkMacSystemFont, Segoe UI, Noto Sans, Helvetica, Arial, sans-serif"
  themeVariables:
    fontSize: "16px"
    primaryColor: "#f3ead6"
    primaryTextColor: "#1f2a1f"
    primaryBorderColor: "#2f5d50"
    lineColor: "#4f7f70"
    textColor: "#1f2a1f"
    edgeLabelBackground: "#fdfaf3"
    clusterBkg: "#faf6ee"
    clusterBorder: "#8a9a95"
    titleColor: "#1f2a1f"
  sequence:
    actorMargin: 24
    messageMargin: 24
    width: 120
---
flowchart TB
    accTitle: Where does my change go?
    accDescr: A security issue goes to the private route, never a public issue or a pull request. Everything else is checked where it lives, opened as a pull request against main, then reviewed and merged by a maintainer. A release is a separate maintainer action from a pushed tag.
    start(["You have a change"]) --> security{"Is it a security issue?"}
    security -->|yes| sec["admin@voyagerforge.dev<br/>never a public issue, never a PR<br/>see SECURITY.md"]
    security -->|no| scope{"What does it touch?"}
    scope -->|an engine package| pkg["tooling/hive-*<br/>one venv, one distribution"]
    scope -->|product documentation| docs["docs/"]
    scope -->|policies · templates · workflows| meta["Root files · .github/ · tools/"]
    pkg --> test["uv sync --extra dev && uv run pytest -q<br/>ruff check . · mypy the package"]
    docs --> doccheck["python3 tools/check-docs.py<br/>python3 tools/render-diagrams.py"]
    meta --> metaok["actionlint · tools/check-docs.py"]
    test & doccheck & metaok --> pr["Open a pull request against main<br/>ci-ok must be green"]
    pr --> review{{"A maintainer reviews<br/>discussion on the thread"}}
    review --> merge{{"A maintainer merges"}}
    merge --> rel{"Is this a release change?"}
    rel -->|no| done["Lands on main"]
    rel -->|"yes · a maintainer action, not a PR decision"| cut["tools/build-release.sh · verify-clean-install.sh<br/>then a pushed v* tag · see GOVERNANCE.md"]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class start actor
    class sec boundary
    class review,merge gate
```

## Releases

You do not cut one, but it is worth knowing what a version means here: the published
distributions ship as one engine at one version, and
[tools/released-packages.sh](tools/released-packages.sh) is the one place that set is stated.

**Do not add a changelog entry to a pull request, and do not add a changelog file.** There is no
changelog in this repository on purpose - a hand-maintained one rots, and nothing here generates
one. The annotated tag is the record: `tools/set-release-version.sh` stamps the version, and the
tag message written at release time says what changed
([where to read it](docs/architecture/engine-distribution.md)). Put the "why" in your commit message
instead, where it is already expected.

## Licensing

By opening a pull request you offer your contribution under the
[Apache License 2.0](LICENSE), the same terms as the rest of the repository. There is no separate
contributor licence agreement to sign.

## Security

Please do not report a vulnerability in a pull request or a public issue. [SECURITY.md](SECURITY.md)
has the private route.
