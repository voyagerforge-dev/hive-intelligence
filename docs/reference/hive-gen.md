# hive-gen

Shared OKF card library, typed-link vocabulary, deterministic exact-identifier index, record
reader, System One contract, and post-promote console scripts. Package `hivegen`, distribution
`vf-hive-gen`.

> **Model stages deprecated.** `hive-gen`'s legacy taxonomy, assignment, and distillation stages
> are deprecated. Build new corpora with [`hive-ingest`](hive-ingest.md) and publish drafts
> through the [Hive App connector](hive-app.md#file-notes-through-an-assistant). See
> [Deprecated model stages](#deprecated-model-stages) and [Deprecated packages](../deprecated.md).

## Active console scripts (`[project.scripts]`)

All ten scripts ship inside the `vf-hive-gen` wheel. Every script validates its corpus directory
through `hivegen.corpus.require_dir` and refuses unset, empty, or missing directories before
writing anything.

| Command | Mode | Purpose |
|---|---|---|
| `hivegen-conformance-pass` | Deterministic, LLM-free | Normalise frontmatter, set `resource` (`CARD_BASE_URL`, default `/card`), set `timestamp`, and regenerate `## Related` and `# Citations`; unchanged files keep their mtime |
| `hivegen-citation-lint` | Deterministic, LLM-free | Resolve every record ID cited in `sources:`, flag `SOURCE CHANGED` drift, and warn on dense cards (`> 8` substantive docs) |
| `hivegen-index-generate` | Deterministic, LLM-free | Regenerate root `index.md` (the only file holding `okf_version`) and per-product `index.md` |
| `hivegen-corrections-lint` | Deterministic, LLM-free | Lint `correction` cards and validate `corrects:` / `supersedes:` chains |
| `hivegen-memory-lint` | Deterministic, LLM-free | Lint client `memory` cards, validate `supersedes:` chains, and list same-client conflict candidates |
| `hivegen-correction-from-issue` | Deterministic, LLM-free | Parse a forge issue body into a `correction` card (path-traversal guarded) |
| `hivegen-memory-from-issue` | Deterministic, LLM-free | Parse a forge issue body into a `memory` card (`ISSUE_AUTHOR`, path-traversal guarded) |
| `hivegen-facet-pass` | Opt-in System One | Stamp closed-taxonomy `facets:` onto concept cards; **off** unless `TYPESAFE_API_KEY` and `FACET_TAXONOMY_PATH` are both set and the model has a declared calibration posture |
| `hivegen-memory-conflict-score` | Opt-in model judge | Score client memory conflict pairs via `CONFLICT_MODEL`; **fail-safe** (unanswered requests score `1.0`) |
| `hivegen-pr-conflict-gate` | Opt-in model judge | Run conflict scoring on `--changed-file` paths under `clients_dir` and emit a commit-status payload |

Run `<command> --help` for exact positional arguments and flags.

Eight of these scripts arrived at 0.7.0, `hivegen-facet-pass` joined at 0.8.0, and
`hivegen-citation-lint` joined after 0.9.0. Before 0.7.0 the wheel carried
`packages = ["hivegen"]` and nothing else, so the scripts were installable at no version and a
consumer read them from a hand-seeded checkout. From 0.7.0 these commands are the only supported
entry point: the old `tooling/hive-gen/scripts/` paths for them are gone, and a caller still
reading one switches to the command.

**Still in-tree only**, under `tooling/hive-gen/scripts/`, because a maintainer runs them from a
checkout and a consumer does not:

| Script | Job |
|---|---|
| `product_facet_apply.py` | Stamp `product`, `platform`, `version` for one product |
| `version_apply.py` | Derive `version` from source-reference years |
| `regime_classify.py` / `regime_apply.py` | Propose (model) then apply (deterministic) the regime facet |
| `new_correction.py` / `new_memory.py` | Scaffold a draft card from the CLI |
| `run_pipeline.sh` | *(Deprecated)* detached distillation run, logging to `.pipeline/` |

## Core shared library modules

`hive-serve` and `hive-ingest` pin `vf-hive-gen` at the same engine version and share these
deterministic modules:

| Module | Shared responsibility |
|---|---|
| `card.py` | OKF card parser/builder (`build_okf_card`) |
| `links.py` | Closed 7-kind typed link vocabulary (`LINK_KINDS`: `stored_in`, `exposed_by`, `configured_by`, `diagnosed_by`, `contradicts`, `part_of`, `needs`) and validation helpers |
| `promote.py` | `promote()` gate for local `drafts/`: refuses non-`approved` status, existing targets, missing required frontmatter, unknown link kinds, or unresolved `related`/`links` targets |
| `exact_index.py` | Deterministic exact-identifier extractor (`extract_exact_identifiers`, `extract_table_row_identifiers`) and `ExactIdentifierIndex` used by `hive-serve` search |
| `records.py` | Shared reader for extracted source records (`Library`), client scope enforcement, and version-diff checks |
| `systemone.py` | Model-neutral System One contract (`noul_question`, `choice_question`, `parse_noul`, `parse_choice`, `parse_response`, `HttpSystemOne`, `VALIDATED_MODEL_ID = "jev-1.13.0"`, `model_has_calibration_posture`) |
| `corrections.py` / `memory.py` | Pure `record <-> card` serialization seams with zero I/O |
| `corpus.py` / `profile.py` | Strict `require_dir` guard and `corpus-profile.yaml` loader |
| `facets.py` / `facet_taxonomy.py` | Idempotent facet stamping and closed YAML taxonomy validation |

## The citation lint

```bash
hivegen-citation-lint <concepts_dir> [--clients DIR] [--records DIR]
```

Checks every `sources:` entry whose `ref` is a record ID (`<namespace>/<kind>/<name>@<ver>[#<elem>]`)
using the same reader as `hive-serve`'s `get_record`. Plain URLs and document titles are ignored.
Concept cards resolve shared records only; client cards resolve shared plus their own client
records.

- **`ERROR` (exit code `1`):** Cited record/version/element does not exist, `ref` mixes a record
  ID with extra prose, version is missing, frontmatter/record is unreadable, or zero cards exist.
- **`SOURCE CHANGED` (non-fatal, exit `0`):** A newer version of the cited record changed the
  element's text, section title, or tracked-change markup (moving within the same section or
  renumbering sections/tables is not flagged).
- **`WARNING` (non-fatal, exit `0`):** Any concept card citing more than **8** substantive document
  records (ignoring stubs strictly under 400 frontmatter-stripped body bytes when record text is
  accessible; multiple element citations into one document count once). Split dense cards using
  `hiveingest plan-splits`.

## Deprecated model stages

These entry points emit a `DeprecationWarning` and are planned for removal in a later release:

- `python -m hivegen.run` and `scripts/run_pipeline.sh`
- `hivegen.run.generate_drafts`
- `hivegen.taxonomy.propose_taxonomy`
- `hivegen.assign.assign_docs` and `hivegen.assign.classify_doc`
- `hivegen.card.distill_concept`

All active console scripts, shared library modules, `promote()`, and `hivegen-facet-pass` remain
supported. See [Deprecated packages](../deprecated.md#hive-gen-model-stages) for migration notes,
and [Configuration](configuration.md#hive-gen) for environment variables.
