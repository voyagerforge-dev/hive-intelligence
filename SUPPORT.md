# Support

This repository is the **Hive engine**: a set of distributions, deterministic-first retrieval, an
optional System One layer. That is the only thing supported here. A corpus, a deployment, or the
services a deployment talks to are not in this repository and are not supported from it - see
[docs/concepts/how-hive-works.md#product-and-deployment-boundary](docs/concepts/how-hive-works.md#product-and-deployment-boundary)
for the boundary and why it is enforced.

## Where to get help

Use [GitHub issues](https://github.com/voyagerforge-dev/hive-intelligence/issues):

- a [bug report](.github/ISSUE_TEMPLATE/bug_report.yml) when the engine does something the docs
  say it should not,
- a [feature request](.github/ISSUE_TEMPLATE/feature_request.yml) when it cannot do something you
  need,
- a blank issue for anything else, including "how do I…" questions. They are answered too.

Please do not paste a corpus, real customer data or a credential into an issue; describe the shape
instead and reproduce against the synthetic fixture corpus. GitHub Discussions is not enabled on
this repository, so the issue tracker is the community channel as well as the bug tracker.

A vulnerability is **not** an issue: [SECURITY.md](SECURITY.md) has the private route
(`admin@voyagerforge.dev`), and it is the only route for one.

## What is supported

The distributions published to PyPI as one engine at one version.
[What is released](docs/architecture/engine-distribution.md#what-is-released) lists them, and
[the package table](README.md#engine-packages) says what each one does. `vf-hive-zendesk` is
deprecated; see the [deprecation and replacement workflow](docs/deprecated.md#hive-zendesk).
`vf-hive-author` is a deprecated issue-filing service; see the
[deprecation notice](docs/deprecated.md#hive-author).
`vf-hive-prep` is deprecated in favour of `vf-hive-ingest`; see the
[deprecation notice](docs/deprecated.md#hive-prep).

Support and fixes track the **current minor series on PyPI**.
Older minors receive nothing; upgrading to the current minor is the supported path, and the
released packages move together because they ship as one engine at one version. See
[docs/architecture/engine-distribution.md](docs/architecture/engine-distribution.md) for what a
version means and what a consumer pins.

The engine's current version lives in `tooling/*/pyproject.toml`, and `tools/check-docs.py`
keeps install-pin examples in the docs honest against it.

## What to expect

The maintainers are a small team (see [GOVERNANCE.md](GOVERNANCE.md)). There is no support SLA, no
paid helpdesk, and no guaranteed response time on the public tracker: issues and questions are
answered best-effort, in the open, usually in days. If you need a guarantee rather than a best
effort, the same people who maintain the engine also implement it for customers, and a maintainer
can point you at the right conversation - but the public tracker is where the product knowledge
lives, and that is where fixes end up regardless.

## What is not supported from this repository

- **A deployment.** A host, an address, a mount path or a compose file that is yours cannot be
  fixed from here. The commented examples under `tooling/hive-serve/deploy/` and
  `tooling/hive-author/deploy/` (deprecated, for existing consumers) are patterns, and the docs (notably
  [docs/guides/serving-cards.md](docs/guides/serving-cards.md)) describe the pieces a deployment
  has to get right.
- **A corpus.** It is a separate repository owned by whoever curated it; errors in its cards are
  fixed there, by its own review flow.
- **Third-party services** a deployment talks to - a model gateway, a forge, Postgres, object
  storage. A finding in a dependency belongs upstream first; tell us as well if it reaches a
  user through how we call it.
- **New features for `vf-hive-zendesk`.** See the
  [deprecation and replacement workflow](docs/deprecated.md#hive-zendesk).
- **New features for `vf-hive-author`.** The only supported write route is the
  [Hive App connector](docs/reference/hive-app.md#file-notes-through-an-assistant); see the
  [deprecation notice](docs/deprecated.md#hive-author).
- **New features for `vf-hive-prep`.** Use [`hive-ingest`](docs/reference/hive-ingest.md), which
  does not yet extract legacy `.doc`, `.xls` and `.ppt` files and has no route for a scripted run without an assistant session; see
  the [deprecation notice](docs/deprecated.md#hive-prep).
- **New features for `hive-gen`'s model stages.** Taxonomy, assignment and distillation are
  deprecated; see
  [what is deprecated and what replaces it](docs/reference/hive-gen.md#deprecated-model-stages).
- **Anything the engine is not.** Hive retrieves and ranks cards; it does not generate answers,
  host your corpus, or serve your clients. Requests for that belong to the deployment layer, not
  to this repository.