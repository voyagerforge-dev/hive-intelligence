# Governance

How this repository is maintained: who may do what, how decisions get made, and what a
maintainer is responsible for. It is deliberately short - the working rules live in
[CONTRIBUTING.md](CONTRIBUTING.md) and the release mechanics in
[docs/architecture/engine-distribution.md](docs/architecture/engine-distribution.md); this page
names the people-shaped parts those pages assume.

## Maintainers

Hive is maintained by a small team at VoyagerForge who also implement it for customers. There is
no anonymous bus factor: the repository is the engine, and the same people who review pull
requests cut releases and answer security mail. Individual names are not listed here on purpose -
they change more often than the policy - but the group is reachable through the maintainer role
GitHub grants on this repository, and through `admin@karyowms.com` for anything sensitive.

A maintainer can:

- merge a pull request,
- cut a release (push a `v*` tag),
- close an issue or a pull request, with a reason,
- edit repository configuration that GitHub permits editing,
- invite a contributor to the maintainer role.

A maintainer must not:

- merge a pull request that is not green on CI, unless the change is itself a CI repair and says
  so,
- change the released package set, the version, or the publication path outside
  `tools/released-packages.sh` and `tools/set-release-version.sh`,
- publish a release whose wheels have not been built, installed and smoke-run from the artefact
  itself (not from the checkout),
- add a credential or a secret to the repository; publication uses Trusted Publishing and there
  is no token to store.

## How decisions are made

Day-to-day decisions are made by the maintainer reviewing a pull request, in the open, with the
reasoning in the thread. When a decision affects the product rather than a single change - the
candidate union, the serving trust boundary, the release path - it is made as a documented
decision, the way this repository's architecture pages record theirs, and is expected to survive
with the reasoning attached.

Disagreements are settled by discussion on the thread, not by private mail. A proposal that
cannot reach consensus among maintainers is recorded as an open question in the issue rather than
being merged by whoever is fastest.

## Releases

**The release owner is the maintainer who pushes the tag**, and the tag message they write is the
release record: this repository deliberately has no changelog file (a hand-maintained one rots,
and nothing here generates one), so the annotated tag is what says what changed and what it
breaks. See [Releases](README.md#releases-and-distribution) and
[docs/architecture/engine-distribution.md](docs/architecture/engine-distribution.md) for what a
release requires - which is, at minimum, `tools/build-release.sh` and
`tools/verify-clean-install.sh` green from a clean tree, and the released set and its version
untouched by the pull request under review.

A release is irreversible once pushed (PyPI does not allow a version to be re-uploaded), so the
release owner audits what is inside the wheels **before** tagging, and re-checks that the names
they will publish are still free immediately before. The publish workflow guards this further;
the owner is still the person the guard stops.

## Triage and support

- **Issues** are triaged by maintainers; the [issue forms](.github/ISSUE_TEMPLATE/) ask for what
  makes that fast. There is no promised turnaround - see [SUPPORT.md](SUPPORT.md).
- **Pull requests** are read; a stale one is the maintainers' fault rather than a verdict, and a
  nudge on the thread is welcome.
- **Security reports** go to `admin@karyowms.com`, never to a public issue:
  [SECURITY.md](SECURITY.md).

## Becoming a maintainer

Contribution is the only route, and it is open-ended: sustain a record of correct, well-tested,
well-documented changes that match [CONTRIBUTING.md](CONTRIBUTING.md), and a maintainer will
invite you. There is no application form and no tenure; a contributor who stops being active
drops back to contributor rather than holding the role open.

## Scope

This governance covers the **engine repository only**, and only its software: `tooling/`, the
public documentation, the workflows and the release path. A corpus belongs to whoever curated
it and lives in its own repository with its own terms; nothing here governs it. See
[docs/architecture/product-deployment-boundary.md](docs/architecture/product-deployment-boundary.md)
for where the line is drawn and why.

## Code of conduct

Everything above operates under the [Code of Conduct](CODE_OF_CONDUCT.md), which applies to
maintainers as much as to anyone else.