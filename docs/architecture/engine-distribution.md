# Distributing the engine

Consumers pin **one engine at one version** from PyPI rather than pinning a Git tag and
subdirectory. Pinning a PyPI version decouples consumers from where the source lives and removes
source-access credentials from deployment builds.

## What is released

Hive is **one distribution, `vf-hive`, at one version**, with one `uv.lock` and one `hive` command.
Extras keep the dependencies of one job out of the installs of the others.
`tools/released-packages.sh` is the single authoritative list of what a release publishes:

| Distribution | Source | Status |
|---|---|---|
| `vf-hive` | `src/hive/`, root `pyproject.toml` | Active: every job, with extras `serve`, `app`, `ingest`, `dbparse`, `r2`, `local-docling` and `local-ml` |
| `vf-hive-prep` | `tooling/hive-prep/` | [Deprecated](../deprecated.md#hive-prep). Stays apart until its legacy Office formats have a replacement, because its PDF library is AGPL |
| `vf-hive-gen`, `vf-hive-serve`, `vf-hive-app`, `vf-hive-ingest`, `vf-hive-dbparse`, `vf-hive-apispec` | none (removed) | Last released at 0.13.0. No job code: they depend on `vf-hive` at 0.13.0 and keep the [old imports and commands](../deprecated.md#old-distribution-names) |
| `vf-hive-author`, `vf-hive-zendesk` | none (removed) | Last released at 0.13.0, which only says the job is retired |

The `oldnames/` folders, their names in `tools/released-packages.sh` and their release jobs were
removed after the 0.13.0 release that carried them.

[`tooling/hive-reader/`](../../tooling/hive-reader/README.md) is a standalone self-hosted GPU
container service built from its `Dockerfile`, intentionally outside the PyPI release set.
`deploy/serve/Dockerfile` builds a search server image from a checkout, with only the `serve` extra.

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
    accTitle: One version from one tag
    accDescr: The root package and hive-prep are stamped locally with one version, built and smoke-tested from the installed wheels in CI, published as wheels to PyPI via Trusted Publishing on a pushed v tag, and pinned by consumers.
    source[("src/hive · hive-prep")] --> stamp["Stamp one version<br/>tools/set-release-version.sh (local)"]
    stamp --> tag["Pushed v* tag"]
    tag --> build["CI builds and installs<br/>tools/build-release.sh + smoke-installed.py"]
    build --> pypi[("PyPI · wheels only<br/>Trusted Publishing · no token")]
    pypi --> pin(["Consumer pins<br/>vf-hive==X.Y.Z"])
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class source,pypi store
    class pin actor
```

## PyPI wheels and Trusted Publishing

Publication is **PyPI, wheels only, Trusted Publishing, zero API tokens**, triggered exclusively
by a `push` event on a `refs/tags/v*` tag in `.github/workflows/release.yml`.

- **Why not GitHub release attachments:** On a private repository, reading a release through the
  GitHub API needs the fine-grained token permission *Contents (read)*. That is the same permission
  that allows cloning the source, and no download-only permission exists. The option moves the
  credential and does not remove it. For pure Python, the wheel is the source.
- **Minimal artefacts:** Each wheel ships only `[tool.hatch.build.targets.wheel] packages` plus
  `LICENSE` and `NOTICE`. Tests, `examples/`, and deployment files stay out of wheels (no sdists).
- **One GitHub environment per distribution:** PyPI binds a Trusted Publisher to the 4-tuple
  `(owner, repository, workflow, environment)` (`voyagerforge-dev`, `hive-intelligence`,
  `release.yml`, and the distribution's own environment, such as `pypi-vf-hive`). Each distribution has its own environment and independent
  publish job (`fail-fast: false`).
- **Pending publisher setup:** Before tagging the first release of any new distribution, the
  owner must create its GitHub environment and register its pending Trusted
  Publisher on PyPI (PyPI allows at most 3 pending publishers at once, and pending publishers do
  not reserve names). For a new name, the publisher check below also creates the PyPI project,
  which claims the name; the first run of it did so for `vf-hive` before the 0.13.0 tag.
- **Irreversible uploads and `report`:** PyPI refuses re-uploads of an existing version. The final
  `report` job fails the workflow run if any distribution in `tools/released-packages.sh` did not
  record a successful upload. Close a partial release by cutting a **new** version, never by
  re-running the tag. PyPI itself is the authority on what actually landed.

### Verify publishers without publishing

Run the dispatch-only OIDC check before tagging any release that adds a distribution or changes
repository settings:

```bash
gh workflow run release.yml --ref <branch> -f trusted_publisher_check=true
```

This exchanges one OIDC token per environment at `https://pypi.org/_/oidc/mint-token` and reports
HTTP `200` without building or uploading anything. For a name PyPI does not have yet, the exchange
also creates the PyPI project.

## Cutting a release

1. Verify every released package name is claimed (200) or still free (404) on PyPI.
2. Stamp, build, and clean-install test locally:

```bash
tools/set-release-version.sh <X.Y.Z>    # updates pyprojects, internal pins, and the root uv.lock
tools/build-release.sh                  # syncs licences, validates pins/metadata, builds wheels
tools/verify-clean-install.sh           # installs wheels in a credential-free container and runs smoke tests
```

3. Write the release notes to `notes.txt`. Say what changed and what it breaks.
4. Commit the release bump, create an annotated tag (`git tag -a v<X.Y.Z> -F notes.txt`), and push
   the tag.

**Release notes.** The annotated tag message is the release record. Read it on the GitHub Tags page
or offline with `git show v<X.Y.Z>`. The repository keeps no changelog file and no GitHub Releases.

Adding a new package to the release set requires updating `tools/released-packages.sh`, adding an
exercised step in `tools/smoke-installed.py` (otherwise smoke exits `SMOKE INCOMPLETE`), and
adding its publish job and `trusted-publisher-check` entry in `.github/workflows/release.yml`.

## What a consumer pins

Pin one distribution, with the extras for the jobs you run:

```toml
dependencies = [
  "vf-hive[serve,app]==X.Y.Z",
]
```

A corpus repository states its version in an `engine` dependency group, which
[`hive corpus pin`](../reference/hive-corpus.md#pin-and-install) checks.

`vf-hive` starts at the first release after 0.12.0. Check the installed version at runtime with
`hive --version`. Releases up to 0.12.0 shipped as separate `vf-hive-*` distributions;
[Deprecated packages](../deprecated.md#old-distribution-names) says how to move from them.
