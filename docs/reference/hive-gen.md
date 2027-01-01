# hive-gen

Shared OKF card library, typed-link vocabulary, deterministic exact-identifier index, record
reader, System One contract, and the post-promote card commands. Package `hive.gen`, in the base
`vf-hive` install.

> **Model stages deprecated.** `hive.gen`'s legacy taxonomy, assignment, and distillation stages
> are deprecated. Build new corpora with [`hive ingest`](hive-ingest.md) and publish drafts
> through the [Hive App connector](hive-app.md#file-notes-through-an-assistant). See
> [Deprecated model stages](#deprecated-model-stages) and [Deprecated packages](../deprecated.md).

## Card commands

All twelve commands ship inside the `vf-hive` wheel and need no extra. Every command validates its
corpus directory through `hive.core.corpus.require_dir` and refuses unset, empty, or missing
directories before writing anything.

| Command | Mode | Purpose |
|---|---|---|
| `hive cards conformance-pass` | Deterministic, LLM-free | Normalise frontmatter, set `resource` (`CARD_BASE_URL`, default `/card`), set `timestamp`, and regenerate `## Related` and `# Citations`; unchanged files keep their mtime |
| `hive cards citation-lint` | Deterministic, LLM-free | Resolve every record ID cited in `sources:`, flag `SOURCE CHANGED` drift, and warn on dense cards (`> 8` substantive docs) |
| `hive index generate` | Deterministic, LLM-free | Regenerate root `index.md` (the only file holding `okf_version`) and per-product `index.md` |
| `hive index build` | Deterministic, LLM-free | Write the [search index](hive-serve.md#search-index) that `hive serve` reads with `INDEX_PATH`, also over [cards and a store snapshot](corpus-store.md#serve-cards-and-a-snapshot-together) |
| `hive cards corrections-lint` | Deterministic, LLM-free | Lint `correction` cards, validate `corrects:` / `supersedes:` chains, and report each shared card whose header cannot be read |
| `hive cards memory-lint` | Deterministic, LLM-free | Lint client `memory` cards, report each whose header cannot be read, validate `supersedes:` chains, and list same-client conflict candidates |
| `hive cards export-notes` | Deterministic, LLM-free | Write approved shared cards as Markdown notes with `[[links]]`, grouped by taxonomy area, with an `index.md` |
| `hive cards correction-from-issue` | Deterministic, LLM-free | Parse a forge issue body into a `correction` card (path-traversal guarded) |
| `hive cards memory-from-issue` | Deterministic, LLM-free | Parse a forge issue body into a `memory` card (`ISSUE_AUTHOR`, path-traversal guarded) |
| `hive cards facet-pass` | Opt-in System One | Stamp closed-taxonomy `facets:` onto concept cards; **off** unless `TYPESAFE_API_KEY` and `FACET_TAXONOMY_PATH` are both set and the model has a declared calibration posture |
| `hive cards memory-conflict-score` | Opt-in model judge | Score client memory conflict pairs via `CONFLICT_MODEL`; **fail-safe** (unanswered requests score `1.0`) |
| `hive cards pr-conflict-gate` | Opt-in model judge | Run conflict scoring on `--changed-file` paths under `clients_dir` and emit a commit-status payload |

Run `<command> --help` for exact positional arguments and flags.

The commands were separate `hivegen-*` scripts in the `vf-hive-gen` distribution up to 0.12.0.
[Deprecated packages](../deprecated.md#old-distribution-names) maps the old names to these.

**Still in-tree only**, under `scripts/corpus/`, because a maintainer runs them from a
checkout and a consumer does not:

| Script | Job |
|---|---|
| `product_facet_apply.py` | Stamp `product`, `platform`, `version` for one product |
| `version_apply.py` | Derive `version` from source-reference years |
| `regime_classify.py` / `regime_apply.py` | Propose (model) then apply (deterministic) the regime facet |
| `new_correction.py` / `new_memory.py` | Scaffold a draft card from the CLI |
| `run_pipeline.sh` | *(Deprecated)* detached distillation run, logging to `.pipeline/` |

## Core shared library modules

`hive serve` and `hive ingest` share these deterministic `hive.gen` modules:

| Module | Shared responsibility |
|---|---|
| `card.py` | OKF card parser/builder (`build_okf_card`) |
| `links.py` | Closed 7-kind typed link vocabulary (`LINK_KINDS`: `stored_in`, `exposed_by`, `configured_by`, `diagnosed_by`, `contradicts`, `part_of`, `needs`) and validation helpers |
| `promote.py` | `promote()` gate for local `drafts/`: refuses non-`approved` status, existing targets, missing required frontmatter, unknown link kinds, or unresolved `related`/`links` targets |
| `exact_index.py` | Deterministic exact-identifier extractor (`extract_exact_identifiers`, `extract_table_row_identifiers`) and `ExactIdentifierIndex` used by `hive serve` search |
| `records.py` | Shared reader for extracted source records (`Library`), client scope enforcement, and version-diff checks |
| `systemone.py` | Model-neutral System One contract (`noul_question`, `choice_question`, `parse_noul`, `parse_choice`, `parse_response`, `HttpSystemOne`, `VALIDATED_MODEL_ID = "jev-1.13.0"`, `model_has_calibration_posture`) |
| `corrections.py` / `memory.py` | Pure `record <-> card` serialization seams with zero I/O |
| `corpus.py` / `profile.py` | Strict `require_dir` guard and `corpus-profile.yaml` loader |
| `facets.py` / `facet_taxonomy.py` | Idempotent facet stamping and closed YAML taxonomy validation |

## The citation lint

```bash
hive cards citation-lint <concepts_dir> [--clients DIR] [--records DIR]
```

Checks every `sources:` entry whose `ref` is a record ID (`<namespace>/<kind>/<name>@<ver>[#<elem>]`)
using the same reader as `hive serve`'s `get_record`. Plain URLs and document titles are ignored.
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
  `hive ingest plan-splits`.

## Linked notes

```bash
hive cards export-notes <corpus_dir> <notes_dir>
```

Writes a corpus as plain Markdown notes with `[[links]]`, for a tool that draws a map of the cards
or tracks progress through them. `<corpus_dir>` is the corpus root, the folder that holds
`concepts/`. `<notes_dir>` must be new or empty and outside the corpus. The command calls no model
and needs no network. The same corpus always gives the same files.

**What is exported.** Every `concept` and `correction` card under `concepts/` with
`status: approved`. A card with no `status` is not approved. A correction of a card that is not
exported is left out with it. `clients/` is never read, and database
objects (`db/` folders) are never written. The command reads the folder layout and not Git, so a
plain Markdown export that keeps this layout reads the same way.

**Layout.**

```text
<notes_dir>/
  index.md                                  one `##` section per area, linking its notes
  concepts/<product>/<area>/<card>.md
  concepts/<product>/<area>/corrections/<card>.md
  concepts/<product>/<card>.md              a card that no taxonomy puts in an area
```

A card's area comes from the taxonomy files at the corpus root that list its file name:
`taxonomy.<product>.<area>.yaml` for one product, or `taxonomy.<area>.yaml` for all of them. A file
named `*.draft.yaml` is ignored. If two taxonomies list a card, the first by file name wins. A
correction sits in the area of the card it corrects.

**Notes.** Each note keeps `id` (the card id, which stays the same when a card moves between areas),
`title`, `type`, `description`, `product` and `tags`, followed by the card's text. The card's
`related`, `links` and `corrects` fields become the `## Linked cards` list, and a corrected card
links back to its correction. The `## Related` list that `conformance-pass` generates is replaced by
it. Other text is copied as it is, so `[[...]]` written in a card's own text stays, and a tool may
count it as a link that leads nowhere.

**Links that are left out or refused.** A link names a card by its id. A link to a database object
or to a card that is not exported, such as a draft, is left out, and the command prints how many. A
link to a client card, or to anything that is not a card id under `concepts/`, stops the run. The
message names each such link and nothing is written.

## Deprecated model stages

These entry points emit a `DeprecationWarning` and are planned for removal in a later release:

- `python -m hive.gen.run` and `scripts/corpus/run_pipeline.sh`
- `hive.gen.run.generate_drafts`
- `hive.gen.taxonomy.propose_taxonomy`
- `hive.gen.assign.assign_docs` and `hive.gen.assign.classify_doc`
- `hive.gen.card.distill_concept`

All card commands, shared library modules, `promote()`, and `hive cards facet-pass` remain
supported. See [Deprecated packages](../deprecated.md#hive-gen-model-stages) for migration notes,
and [Configuration](configuration.md#hive-gen) for environment variables.
