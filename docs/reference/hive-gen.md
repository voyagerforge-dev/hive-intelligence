# hive-gen

> **Model stages deprecated.** Taxonomy, assignment and distillation are deprecated and planned
> for removal in a later release. Ingest with
> [`hive-ingest` on the assistant route](hive-ingest.md#use-it-from-an-assistant) (`vf-hive-ingest`,
> on PyPI from its first release) and publish through the
> [Hive App connector](hive-app.md#file-notes-through-an-assistant), where reviewers approve cards.
> The package stays in the published engine group: see
> [what is deprecated and what stays](#deprecated-model-stages).

Atomic markdown to concept cards. Package `hivegen`, distribution `vf-hive-gen`. The pipeline runner
has no console script: run it as `python -m hivegen.run`. The distribution does ship `hivegen-*`
commands - see [Scripts](#scripts).

Also hosts the card model, corrections and memory serialisation, the record reader and the
post-promote scripts.

Narrative version: [building a corpus](../guides/building-a-corpus.md).

## The flow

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
    accTitle: The hive-gen flow
    accDescr: load reads an area. taxonomy asks the model for a concept list, which a person edits and saves at gate 1. assign and distill are model calls that write drafts; a person flips each draft's status to approved at gate 2. promote moves approved, valid drafts into concepts.
    load["load area"] --> taxonomy["taxonomy"]
    taxonomy --> gate1{{"Gate 1<br/>edit and save the taxonomy"}}
    gate1 --> assign["assign"] --> distill["distill"] --> drafts[("drafts/")]
    drafts --> gate2{{"Gate 2<br/>flip status to approved"}}
    gate2 --> promote["promote()"] --> concepts[("concepts/&lt;product&gt;/")]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class taxonomy,assign,distill model
    class gate1,gate2 gate
    class drafts,concepts store
```

```bash
CARD_CORPUS_ROOT=/path/to/your/corpus SLICE_AREA=<area> uv run python -m hivegen.run
```

`CARD_CORPUS_ROOT` is the card corpus working tree, and is required. The taxonomies, `drafts/` and
`.pipeline/` are read and written there. It is **not** hive-prep's `CORPUS_ROOT`, which names the raw
documents going in. See [where the corpus is](configuration.md#where-the-corpus-is) for why it is not
derived and why the two are named apart.

The documents come from `ATOMIC_DIR` by default (`ATOMIC_SOURCE=local`). An unset, empty or
invalid directory stops the run before profile lookup or remote access; it never selects R2.
To read R2, set `ATOMIC_SOURCE=r2` explicitly and configure `R2_ENDPOINT`, `R2_BUCKET` and
`R2_PREFIX` plus the credentials. R2 mode ignores `ATOMIC_DIR`, including profile discovery beside
it; use `CORPUS_PROFILE` or a profile in the working directory instead. Existing R2 configurations
must add `ATOMIC_SOURCE=r2`. Only `local` and `r2` are accepted; an empty selector is invalid.

A run that loads **no documents** refuses either way, naming the source and the filter that
produced zero. That is not fussiness: gate 1 hands the inventory to a
prompt asking for 25-45 concepts, so an empty one makes the model invent a taxonomy and
`write_taxonomy` persists the invention into the corpus as though it had been derived.

If no `taxonomy.<area>.yaml` exists **there**, the run proposes one to
`taxonomy.<area>.draft.yaml` and stops. Edit it, save it under the non-draft name, and run again to
get drafts. Both gates print the full path they read and wrote, because a taxonomy proposed while an
approved one sits in a directory nobody looked at is the one failure a bare filename cannot show
you.

Draft generation is **idempotent** (an existing draft is never overwritten) and **per-concept fault
tolerant** (a failure on one concept is reported and skipped rather than killing the run).

## Deprecated model stages

| Deprecated entry point | Stage |
|---|---|
| `python -m hivegen.run`, and `scripts/run_pipeline.sh` which detaches it | the pipeline over all three |
| `hivegen.run.generate_drafts` | assignment, then distillation |
| `hivegen.taxonomy.propose_taxonomy` | taxonomy |
| `hivegen.assign.assign_docs` and `classify_doc` | assignment |
| `hivegen.card.distill_concept` | distillation |

Each still works as described on this page, and now raises a `DeprecationWarning` that names the
replacement. A call warns once, whichever other stages it goes on to run. Python's default filters
show the warning for `python -m hivegen.run` and for a call from a script run directly; a call from
an imported module needs the filters to allow it. `run_pipeline.sh` also prints the notice to the
terminal, because the run it starts only writes to a log.

Everything else stays, without a warning: the card model (`hivegen.card.build_okf_card`), reading
and writing a taxonomy file, `promote()`, the facet stamp scripts, `hivegen-facet-pass`,
`hivegen-conformance-pass`, `hivegen-index-generate`, the other `hivegen-*` commands, corrections,
memory, records, the System One contract and the model client in `llm.py`, which `hive-serve` and
the conflict judge also use. The re-topic and regime classification passes call a model, but they
are not among the three deprecated stages.

## Modules

| Module | Purpose |
|---|---|
| `load.py` | read atomic markdown, slice the corpus into one functional area |
| `links.py` | authoritative closed 7-kind typed-link vocabulary (`LINK_KINDS`) and frontmatter link helpers |
| `taxonomy.py` | propose a concept taxonomy for an area (`propose_taxonomy` deprecated); read and write taxonomy YAML |
| `assign.py` | classify each document into exactly one concept, or exclude it (`assign_docs`, `classify_doc` deprecated) |
| `card.py` | card model (`build_okf_card`) and concept distillation (`distill_concept` deprecated) |
| `promote.py` | validate approved drafts and move them into the corpus |
| `facets.py` | facet helpers: read, idempotent stamp (including `facets:` mappings), cross-facet lint, version derivation |
| `facet_taxonomy.py` | load and validate the closed facet taxonomy YAML |
| `classify_facets.py` | classify concept cards against the closed facet taxonomy via System One |
| `systemone.py` | model-neutral System One judgment contract (`Noul`, `Choice`, `parse_choice`, `parse_response`, `HttpSystemOne`, calibration posture check), shared with `hive-serve` and `hive-ingest` |
| `classify_regime.py` | propose a regime facet, human-gated, failing safe to `none` |
| `retopic.py` | re-topic a generic bucket in `ATOMIC_DIR` into a controlled guide-topic vocabulary |
| `corrections.py` | record and card serialisation for corrections |
| `records.py` | read [records](hive-serve.md#records): ids, client scope, elements and what a newer version changed. Shared with `hive-serve` |
| `exact_index.py` | deterministic exact-identifier extractor (`extract_exact_identifiers`, `extract_table_row_identifiers`) and in-memory `ExactIdentifierIndex` with strict token boundaries. Shared with `hive-serve` |
| `memory.py` | record and card serialisation for client memory |
| `run.py` | orchestrate the gate-aware pipeline (deprecated) |
| `deprecation.py` | the notice on the [deprecated model stages](#deprecated-model-stages) |
| `llm.py` | OpenAI-compatible chat client with defensive JSON extraction |
| `config.py` | typed settings (`Settings` and `FacetPassSettings`) |
| `profile.py` | the corpus profile: a corpus's domain vocabulary as data rather than as code |
| `corpus.py` | `require_dir`: refuse a configured corpus path that is unset or not a directory, naming the setting. Shared with `hive-serve` |
| `scripts/` | the installed `hivegen-*` commands, each a thin `main()` over the modules above - see [Scripts](#scripts) |

## Slicing

One taxonomy call spanning a whole corpus produces a bad taxonomy, so work is sliced by **functional
area** and each run gets its own.

Areas filter on the `topic:` frontmatter the curation stage assigned. Sub-areas carve oversized
single-topic areas into disjoint keyword families: a document matches when its topic is in the
family's set, its filename contains one of the include keywords, and none of the excludes. A
remainder slice has no includes and excludes every keyword claimed by the named families.

Configure these slices in the **corpus profile**, not in engine source. Copy
[`corpus-profile.example.yaml`](../../corpus-profile.example.yaml) into your corpus repository as
`corpus-profile.yaml`, then adapt `areas` (area names mapped to topic values) and `subareas`
(named slices with `topics`, `include` and `exclude`). The same profile supplies `guide_topics`
and `retopic_bucket` for the re-topic pass.

Set [`CORPUS_PROFILE`](configuration.md#hive-gen) to that file. Without an explicit path, hive-gen
looks for `corpus-profile.yaml` in the working directory, then beside `ATOMIC_DIR` (local mode
only for the document generation run). The vocabulary belongs with the corpus; using different
documents does not require editing `load.py` or `retopic.py`.

## The three gates

**Taxonomy.** The highest-leverage gate in the system. Getting the concept list right is most of
getting the corpus right, and a list of titles is far cheaper to fix than a directory of distilled
prose. Expect to merge concepts that are really one thing, split ones that are really two, and
delete ones that are an artifact of document structure rather than a real idea.

**Drafts.** Cards land in `drafts/` with `status: draft`. Read them properly. Watch for
over-summarising: the prompt asks for parameters and rules to be preserved, and a card that has lost
them reads well and is useless to work from.

**Promotion.** `promote()` validates frontmatter and cross-links before moving anything. A draft
linking to a concept that does not exist fails rather than promoting a broken edge.

Distillation is constrained to emit `related` ids drawn from the ids present in its input, so the
link graph cannot invent targets.

### Document run records

The document generation job writes `drafts/.hive-documents.run.json`, or
`.hive-documents.<slice>.run.json` for a named slice, beside the draft cards. The record is
replaced atomically after each attempt to read the configured source and generate. It reports
`schema_version: 1`, `job: documents`, UTC `started_at` and `finished_at`, `input` (source, slice
and document count), `cards_written`, `outcome` and `failures` (counts by reason). Gate 1 records
`awaiting_approval` and zero cards; a skipped existing draft is not a write. An isolated draft
failure makes the run `partial`, while a fatal failure is recorded as `failed` without changing
the command's error. Document contents and raw error messages are not stored in the record.
A record that cannot be written is logged as a warning and skipped; it never fails the job.

## Post-promote scripts

In order:

| Step | Does |
|---|---|
| `scripts/product_facet_apply.py` | stamp the product facet (for scripted builds from atomic markdown) |
| `hivegen-conformance-pass` | normalise frontmatter, write `resource`, add `## Related` and `# Citations` |
| `hivegen-citation-lint` | resolve every record id cited in `sources:` and flag changed source versions |
| `hivegen-index-generate` | regenerate the root and per-product `index.md` |

Optionally `hivegen-facet-pass` (System One closed-taxonomy facets, off unless `TYPESAFE_API_KEY`
and `FACET_TAXONOMY_PATH` are both set), `scripts/regime_classify.py` with
`scripts/regime_apply.py`, and `scripts/version_apply.py`.

`hivegen-conformance-pass` reads its URL base from `CARD_BASE_URL`. Cards are portable; the URL they
resolve under is not. It writes a card only when the regenerated text differs from the text
read, leaving unchanged cards and their modification times untouched. Its `processed` count
includes unchanged cards, and the section counts describe the generated content, not writes.

`hivegen-index-generate` writes `okf_version` into the root index. That is **the only place** format
version metadata belongs: a corpus has a format version, not each card.

## Authoring seams

`corrections.py` and `memory.py` are pure serialisation between a record and a card file, with no
I/O and no network. The CLI paths and the issue-form automation share them, so a card authored
either way is byte-identical.

`hivegen-memory-conflict-score` and `hivegen-pr-conflict-gate` score a submission against
existing cards and publish a commit status. Hive ships the check; the scheduler that runs it is
deployment-side. `hivegen.scripts.pr_conflict_gate` is also importable, and a caller with glue of
its own composes `pr_touches_memory`, `score_tree` and `verdict_to_status` directly rather than
shelling out.

`hivegen-pr-conflict-gate` decides what to score by matching `--changed-file` values against
`clients_dir`, so the two must share a base: **run it from the directory the changed paths are
relative to** - the repository root, for `git diff --name-only` output - and give `clients_dir` as a
path under it. `clients_dir` must name the clients tree itself, not the directory the gate runs from.
A corpus below the root is matched at its own prefix rather than at `clients/`, while a `clients_dir`
outside the working directory, or equal to it, is refused rather than answered, because a gate that
matches nothing posts green over a memory change nothing scored. Beneath those three the same
refusal catches a `clients_dir` that is simply the wrong tree: **a changed memory card that is
still in the tree, while `clients_dir` holds no memory card at all, is refused**, since the two
disagree about where memory lives and no verdict could be about anything. That is the
contradiction rather than a heuristic. A changeset whose memory cards are all *gone* from the tree
is a deletion instead, and succeeds: there is no new claim left for anything to contradict. Cards
that exist but share no subject are the ordinary healthy outcome and also print `state: success`.
A run with no `--changed-file` at all, and a run with no gateway configured, are refused for the
same reason. `hivegen-memory-conflict-score` is the advisory sibling: with no gateway it prints
the candidate pairs and does not fail the step, and with one it exits non-zero only on a blocking
conflict.

## The model client

`ChatLLM` is a Protocol, so tests inject fakes and no test touches a network.

`extract_json` strips `<think>...</think>` blocks before parsing. Reasoning models wrap
chain-of-thought whose prose contains braces, and parsing that as JSON produces confident nonsense.
It then takes a fenced JSON block, or the first `{` to last `}` span, returning `None` on any
failure.

`BifrostChat.complete` posts an OpenAI-compatible request at temperature 0 by default and retries
transient errors with linear backoff, returning `None` on final failure. `BIFROST_TEMPERATURE=omit`
leaves the `temperature` field out of the request: set it for a model that rejects the field, such
as `claude-sonnet-5-5` and `claude-opus-5-5`, which answer HTTP 400 "`temperature` is deprecated
for this model". A number sends that number. **Callers treat `None` as a hard failure**, so a
network blip never masquerades as a model decision.

## Internals

Module-level detail for the library modules, promotion gate and authoring seams.

### `load.py`

Reads atomic markdown into a source-agnostic `Doc {id, name, text}`, so the rest of the package
does not know or care where documents came from. `load_area_local` and `load_subarea_local` apply
the slice filter from the corpus profile; `load_docs_local` with no filter takes everything.

### `taxonomy.py`, `assign.py`, `card.py`

`taxonomy` proposes a per-area concept list. `assign` classifies each document into exactly one
concept id or `exclude`, so a document cannot inflate two cards with the same content.

`card` distils a concept plus its assigned documents into `{title, description, tags, related,
body}`. Two constraints are enforced in code rather than trusted to the prompt:

- The valid `related` ids are **listed in the prompt**, and
- the response is **filtered against that set** on the way out.

That double enforcement is why cross-links are not hallucinated. A prompt instruction alone would
be followed most of the time, and the failures would be plausible-looking ids that resolve to
nothing.

### `promote.py`

The gate-3 mechanism, and it refuses more than it accepts:

| Refuses | Why |
|---|---|
| `status` is not `approved` | drafts are not knowledge |
| a card already exists at the target path | promotion never overwrites |
| any `related:` or `links:` id does not resolve | a dangling edge is a broken graph |
| a `links:` entry is malformed or its `kind` is unknown | the link vocabulary is [closed](../concepts/cards.md#links-and-citations) |
| required frontmatter missing | the card cannot be indexed |

It returns `(promoted, invalid)` rather than raising, so one bad draft does not block a batch. The
last four land in `invalid` with their reason; a draft that is not `approved` is passed over
silently, named in neither list.

### `llm.py`

`BifrostChat` is an OpenAI-compatible client with bounded retry and a `User-Agent` it sets on every
request, which is what makes per-stage cost and quality separable in whatever observability the
deployment runs.

`extract_json` strips `<think>…</think>` blocks before parsing. **Reasoning models wrap
chain-of-thought in those tags**, and the JSON that follows is unparseable without removing them
first. Without this, a model switch looks like a total pipeline failure.

### `facets.py`, `classify_regime.py`, `retopic.py`

`facets` stamps and reads `product`, `platform`, `version`, `regime` and closed-taxonomy `facets:`
mappings **idempotently**, and lints across facets. `classify_regime` is the model-backed proposer,
human-gated and fail-safe. `retopic` (`python -m hivegen.retopic [--apply] [--limit N]`)
re-classifies atomic markdown documents in `ATOMIC_DIR` whose `topic:` matches
`profile.retopic_bucket` into `profile.guide_topics`, rewriting their `topic:` frontmatter in
place.

### `corrections.py`, `memory.py`

Each is a **pure `record ⇄ card` serialization seam** with no I/O, shared by three callers: the
CLI scripts, the issue-to-card workflows, and [`hive-author`](hive-author.md) (deprecated).

That is the point of them. Three authoring paths that built cards independently would drift, and
the drift would show up as cards that lint differently depending on how they were filed.

## Scripts

The post-promote and authoring tools. The deterministic post-promote commands
(`hivegen-conformance-pass`, `hivegen-citation-lint`, `hivegen-index-generate`) are **idempotent
and LLM-free**, so re-running over a whole corpus is safe and leaves conformant cards untouched.
`hivegen-facet-pass` and `scripts/regime_classify.py` call a model and are opt-in.

**Installed commands.** These ship in the wheel as `[project.scripts]` console scripts, so a
consumer that pins `vf-hive-gen` gets them without reading a file off a host. They live in
`hivegen/scripts/` and each is a thin `main()` over the library. Every one of them puts its corpus
argument through `corpus.require_dir` first, so an unset, empty or absent directory is refused
naming that argument rather than globbed over from the working directory - `hivegen-conformance-pass`
rewrites cards in place, so it refuses before it writes anything.

| Command | Job |
|---|---|
| `hivegen-conformance-pass` | set `resource`, add `timestamp`, regenerate `## Related` and `# Citations` |
| `hivegen-facet-pass` | classify concept cards against the closed facet taxonomy (System One) and stamp a `facets:` block - **OFF unless `TYPESAFE_API_KEY` and `FACET_TAXONOMY_PATH` are both set** (and OFF for a model id without a declared calibration posture) |
| `hivegen-index-generate` | write the root and per-product `index.md` |
| `hivegen-correction-from-issue` / `hivegen-memory-from-issue` | parse an issue-form body into a card |
| `hivegen-corrections-lint` / `hivegen-memory-lint` | structural lint, plus same-client conflict candidates |
| `hivegen-citation-lint` | resolve every record id that cards cite, and flag changed sources: see [the citation lint](#the-citation-lint) |
| `hivegen-memory-conflict-score` | the model conflict judge, **fail-safe: any error scores as a conflict** |
| `hivegen-pr-conflict-gate` | turn the conflict verdict into a commit-status payload |

`hivegen-facet-pass` leaves a dimension unlabelled when its Choice is malformed or ambiguous,
selects `none`, or falls below the confidence floor. The shared parser requires finite numeric
probabilities and confidence in [0, 1], exactly the offered probability keys, a sum within
0.000001 of 1, and a stated choice that uniquely leads the distribution. It refuses booleans,
ties, contradictory choices and unoffered labels rather than repairing the response. Valid
independent dimensions can still be stamped; when none qualifies, the card stays unchanged.
Existing facet blocks remain untouched. These are the same deterministic
[Choice checks used by serving](hive-serve.md#semantic-layer-optional-off-by-default).

Eight of these arrived at 0.7.0, `hivegen-facet-pass` joined at 0.8.0, and `hivegen-citation-lint`
joined after 0.9.0. Before 0.7.0 the wheel carried `packages = ["hivegen"]` and nothing else, so
they were installable at no version and a consumer read them from a checkout somebody had seeded by
hand. From 0.7.0 these commands are the only supported entry point: the old
`tooling/hive-gen/scripts/` paths for them are gone, and a caller still reading one switches to the
command.

**Still in-tree only**, under `tooling/hive-gen/scripts/`, because they are corpus-build tools a
maintainer runs from a checkout rather than a consumer's command line:

| Script | Job |
|---|---|
| `product_facet_apply.py` | stamp `product`, `platform`, `version` for one product |
| `version_apply.py` | derive `version` from source-reference years |
| `regime_classify.py` / `regime_apply.py` | propose (model) then apply (deterministic) the regime facet |
| `new_correction.py` / `new_memory.py` | scaffold a draft card from the CLI |
| `run_pipeline.sh` | *(deprecated)* detached distillation run, logging to `.pipeline/` |

The issue-parsing commands are **path-traversal guarded**: when the corpus profile declares
`facets.product`, the product is checked against that allowlist (skipped if no products are
declared), and a client id must match `\A[a-z0-9-]+\Z`. `hivegen-memory-from-issue` also reads
`ISSUE_AUTHOR` from the environment for `submitted_by`. They parse attacker-influenceable text
(an issue body) into a filesystem path, so this is load-bearing rather than defensive decoration.

## The citation lint

```bash
hivegen-citation-lint <concepts_dir> [--clients DIR] [--records DIR]
```

A card cites a [record](hive-serve.md#records) in `sources:`. The `ref` of that source is the record
id alone, for example `acme/doc/widget-design@v1.2#t4.r9`. A source that is plain text counts as a
`ref`. The lint resolves each record id with the reader that `get_record` of `hive-serve` uses. It
calls no model.

- `--records` names the folder of shared records, one folder for each product. The lint refuses a
  folder that holds no record in a product folder.
- `--clients` names the `clients/` folder of the corpus. The lint then also checks the cards of each
  client, and it reads the records of each client.
- A card in `concepts/` resolves only shared records. A card of a client also resolves the records of
  that client.
- A `ref` that is not a record id, such as a URL or the name of a document, is not checked.

An `ERROR` line makes the exit code 1. The lint reports an error for these cases:

- A cited record, version or element does not exist.
- A `ref` holds a record id and other text.
- A `ref` names a record and leaves the version off.
- The lint cannot read a record or the front matter of a card.
- The lint finds no card.

A `SOURCE CHANGED` line is a flag for a person to review. It does not change the exit code. The lint
flags a citation when the newest version of the record no longer holds the cited element as the
cited version says it. These rules apply:

- A row that moved inside its section or sheet is not a change. A new number of a section, a table or
  a figure is not a change.
- A row that moved to a section with another title is a change.
- A new or removed tracked-change mark on the cited element is a change.
- The version numbers of the file names give the order of the versions. If a version has no number,
  the time of extraction gives the order. If that order is also unknown, the lint compares the cited
  version with each of the other versions.

A `WARNING` line is also non-fatal and does not change the exit code. The lint warns when a concept
card cites more than **8** substantive document records (ignoring stub document records strictly under
400 frontmatter-stripped body bytes when the record text is accessible, and falling back to the
unique cited document-record count when records are not present). Multiple element citations into
the same document record count once.

The last line gives the number of cards, citations, errors, changed-source flags and warnings.

## Tests

Fakes only; the model client is injected, so nothing in the suite makes a network call. A few
assertions need the card-submission surface that ships with a corpus and skip with a stated reason
without it. Use `uv run pytest --collect-only -q` in `tooling/hive-gen/` for the current inventory
rather than a count written down here.

## Configuration

See [configuration](configuration.md#hive-gen).

## Gotchas

**The taxonomy file name is the gate.** The run writes `taxonomy.<area>.draft.yaml` and reads
`taxonomy.<area>.yaml`. Leaving the draft suffix in place means the gate never opens and the run
keeps proposing.

**`BIFROST_TIMEOUT_S` defaults to 300 for a reason.** Reasoning models can be slow, and a short
timeout makes every retry time out too, turning a slow run into zero results.

**`MAX_CHARS` truncates source input per distillation call.** A concept with more source material
than the budget is distilled from a prefix, silently. Split the concept rather than raising it.
