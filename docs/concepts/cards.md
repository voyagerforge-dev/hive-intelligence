# Cards

A card is a markdown file with YAML frontmatter. That is the whole format. It is readable in any
editor, diffable in any review tool, and greppable without a running service.

The format is **OKF**, and it is deliberately separate from Hive. Hive can serve OKF cards it did
not write, and cards Hive writes are readable by anything that understands the format.

## Anatomy

```markdown
---
type: concept
title: Widget Calibration Routine
description: How a widget is calibrated after assembly, including the default
  tolerance and the recalibration interval.
product: widget
platform: bench
tags: [calibration, tolerance]
related:
  - widget/assembly-process
  - widget/widget-registry
sources:
  - kind: document
    ref: "Bench Operations Guide, section 4"
---

## Overview

A widget is calibrated after assembly and before sealing...
```

## Ids come from paths

A card has no `id` field. Its id is its path under the corpus root, without the `.md`:

```
concepts/widget/calibration-routine.md   ->   widget/calibration-routine
concepts/widget/db/tables/ORDERS.md      ->   widget/db/tables/ORDERS
```

This is a deliberate constraint, not a shortcut. An id that lives in frontmatter can drift from the
file that holds it, can be duplicated across files, and gives you two things to keep in step. A
path-derived id cannot be wrong, because the filesystem enforces uniqueness for you. Renaming a
card changes its id, which is correct: it is a different card now, and every link to the old id
breaks loudly rather than resolving to something stale.

The corollary is that **the folder layout is part of the contract**. Products are top-level folders
under `concepts/`; clients are top-level folders under `clients/`.

## The lifecycle of a card

A card carries one lifecycle field, `status`, and each package recognises the values its own job
needs.

On the active route, assistants draft cards from [`hive-ingest`](../reference/hive-ingest.md)
records and placement proposals (or from project work) and file them as `status: draft` through
the [Hive App connector](../reference/hive-app.md#file-notes-through-an-assistant). Reviewers
approve or decline them through the same connector, and project members can inspect the drafts in
Notes. Approved cards publish to the corpus with `status: approved` (see
[Note dates and state](#note-dates-and-state)).

> **Deprecated.** `hivegen.card.distill_concept`, shown in the legacy `drafts/` promotion flow
> below, is part of `hive-gen`'s [deprecated model stages](../reference/hive-gen.md#deprecated-model-stages).
> `hivegen.promote.promote` itself stays active for existing consumers that promote local drafts.

In the local `drafts/` promotion path, `hivegen.card` writes `draft`, and `hivegen.promote.promote`,
the only thing that moves a file out of `drafts/`, moves nothing that is not already `approved`:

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
stateDiagram-v2
    accTitle: What promote moves, and what it leaves
    accDescr: In the local drafts path, a card is written into drafts with status draft (historically by the deprecated hivegen.card.distill_concept). A person edits it and sets its status to approved, and promote moves it into concepts. A draft that validate_card rejects is held back until the person fixes it.
    direction TB
    state "in drafts/, status draft" as draft
    state "in drafts/, status approved" as approved
    state "in drafts/, held back" as held
    state "in concepts/PRODUCT/, served" as served

    [*] --> draft: draft written (distill_concept deprecated)
    draft --> draft: a person edits the prose
    draft --> approved: a person sets status to approved
    approved --> served: promote moves the file
    approved --> held: validate_card found an error
    held --> approved: the person fixes it
```

A card is held back when a required frontmatter key is missing, when a `related` or `links` target
names no card the corpus or the draft set knows, when a [`links` entry](#links-and-citations) is
invalid, or when a card of that name is already promoted; `promote` names each reason and leaves the
file where it is.

There is no rejected state and no deleted state either. A draft nobody approves simply stays in
`drafts/`: `promote` passes over it, naming it neither among the cards it promoted nor among the
ones it held back, rather than failing the run.

Two more values are expected elsewhere, and a card carrying either is not malformed.
`hive-zendesk` (deprecated) stamps every issue card it emits with `status: distilled`, and re-emits
that card on a later run unless a person has flipped it to `approved`, which it preserves. A correction or
memory card displaced by a newer one is flipped to `status: superseded` and kept in git for
history, which is what `corrections_lint` and `memory_lint` check the `supersedes` graph against;
see [supersede, do not delete](pipeline.md#corrections-fixing-a-card-without-editing-it).

The one value that changes what is served is `approved` on a correction:
`hiveserve.resolver.corrections_by_target` attaches only corrections carrying it, so a correction
in any other state is inert. Memory and issue cards are indexed whatever their `status` says, which
is why a superseded memory left marked `approved` is caught by `memory_lint` rather than by the
resolver. Search is the exception: it skips a project note that is `draft`, `pending` or no longer
current on the day asked, as [the search section](../reference/hive-serve.md#search) sets out.

## The five types

| `type` | Lives in | Purpose |
|---|---|---|
| `concept` | `concepts/<product>/` | the substance: one idea, explained once |
| `correction` | `concepts/<product>/corrections/` | overlays a concept that has gone out of date |
| `dbobject` | `concepts/<product>/db/` | a table, view or routine from a schema, or a record of an API specification |
| `memory` | `clients/<client>/memory/` | something learned about one client |
| `issue` | `clients/<client>/issues/` | something that happened at one client |

For how these types participate in retrieval, see [the resolver's scope rules](../reference/hive-serve.md#the-resolver).
Client scoping is not an identity-based read restriction; [the serving trust boundary](../guides/serving-cards.md#identity-and-what-it-is-not)
sets out the access model.

### concept

The default. Self-contained prose about one idea, cross-linked to related concepts. If you cannot
state what a concept card is about in one sentence in its `description`, it is probably two cards.

### correction

Corrections are the mechanism that lets a corpus stay true without rewriting history.

```yaml
type: correction
title: Calibration tolerance is 0.25 units, not 0.5
corrects: widget/calibration-routine
status: approved
```

`corrects` names the card being corrected. When the resolver returns that card, it attaches the
correction alongside, so the agent sees both the original statement and the amendment.

**A correction is only applied when `status: approved`.** A draft correction is inert. This is easy
to trip over: a correction that looks right in the tree but has no `status` line silently does
nothing, and the corpus continues serving the outdated claim.

That single branch, as `resolver.corrections_by_target` applies it:

```mermaid
---
config:
  look: handDrawn
  handDrawnSeed: 7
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
flowchart LR
    accTitle: A correction applies only when approved
    accDescr: resolver.corrections_by_target returns an approved correction in the bundle beside the card it corrects. A correction with any other status is inert.
    c[("A correction card<br/>corrects: widget/calibration-routine")]
    q{"status: approved?"}
    y["resolve returns it in the bundle,<br/>beside the card it corrects"]
    n["Inert. The tree looks right<br/>and nothing happens."]
    c --> q
    q -->|yes| y
    q -->|no| n
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class c store
```

The original card is never edited. That is the point: you can see what was believed, when it
changed, and who changed it, which is the audit trail that makes a curated corpus trustworthy.

### dbobject

Generated with no model involved: by [`hive-dbparse`](../guides/database-objects.md) from database
schemas, and by [`hive-apispec`](../reference/hive-apispec.md) from API specifications. These are
excluded from the concept index and resolved on demand, because a schema of any size would otherwise
swamp everything else. See [database objects](../guides/database-objects.md), and for API records
[where to put them](../reference/hive-apispec.md#where-to-put-the-records).

### memory

A durable note scoped to one client, usually a deviation from the general case: "this client runs a
tighter tolerance than the standard". Memory cards carry `submitted_by` and reach the corpus
through review rather than being written directly. See
[corrections and memory](../guides/corrections-and-memory.md).

### issue

Something that went wrong at a client, and what resolved it, so the next occurrence is recognised
rather than rediscovered. The importer is deprecated; see the
[`hive-zendesk` deprecation and replacement workflow](../reference/hive-zendesk.md).
Existing `issue` cards remain readable by `hive-serve`.

## Note dates and state

Notes files a draft with the existing `status: draft` and, for a proposed replacement, the existing
`supersedes` link. The optional ISO date headers `since` and `until` mean the first day a fact is
true and the first day it no longer applies. The end date is exclusive. Omitted or empty dates
have no bound. Older cards need no new headers.

Notes calls `draft` **Needs review**, `approved` **Current**, `superseded` **Replaced**, and
`retired` **Retired**. A decline stays only in Notes. A retirement request does not itself change
a card or end its validity. See the [Hive app reference](../reference/hive-app.md).

## Facets

Facets are selection dimensions carried in frontmatter. They narrow what a query can reach without
splitting the corpus into separate stores.

| Facet | Meaning |
|---|---|
| `product` | which product the card belongs to |
| `platform` | which platform or environment it applies to |
| `regime` | which operating regime it assumes |
| `version` | which release it describes |
| `client` | which client it belongs to (memory and issues only). **Derived from the card's path, not read from frontmatter** - a card cannot declare itself into another client's scope |

`product` is the load-bearing one. Cards in different products are lexically distinct and carry no
edges between them, so a query scoped to one product cannot drift into another. This is a soft
filter by design: the isolation comes from the corpus having no cross-product links to follow, not
from a guard that has to be remembered.

`client` is different, and it is worth being precise about how. The resolver derives it from the
card's path and applies it to every listing, search and bundle traversal, so one client's memory and
issue cards never arrive in an answer scoped to another. That is a **retrieval** boundary and it is
enforced consistently.

It is **not** an access control. The client is chosen by the caller, not derived from who the caller
is, and every card sits in one repository that anyone with read access can read in full. A
deployment that needs clients to be unable to reach each other's material needs separate corpora
with separately controlled access. See
[the serving trust boundary](../guides/serving-cards.md#identity-and-what-it-is-not).

## Links and citations

Hive uses a **7-kind light ontology** in card frontmatter. Cards can declare typed `links`, legacy
untyped `related` ids, or both. Each entry in `links` is an object with `to`, `kind`, and an
optional verbatim `source` quote.

```yaml
links:
  - to: widget/db/schemas/core/CalibrationProfile
    kind: stored_in
    source: "Calibration settings persist in CalibrationProfile."
  - to: widget/calibration-setup
    kind: configured_by
```

`kind` must belong to the closed vocabulary of seven values (validated by `hivegen.links`):

| Kind | Meaning |
|---|---|
| `stored_in` | points to a schema card or table card that stores this concept |
| `exposed_by` | points to an operation card or how-to sub-page that exposes this concept |
| `configured_by` | points to a configuration card that sets rules for this concept |
| `diagnosed_by` | points to a troubleshooting card that diagnoses failures in this concept |
| `contradicts` | points to a card with an opposing rule or exception |
| `part_of` | points to a broader parent concept card (including hub-and-child splits) |
| `needs` | points to a prerequisite concept card |

Deterministic code (`hiveingest build-links`) proposes cross-tier `stored_in`, `exposed_by`,
`diagnosed_by`, and `configured_by` links without a model. Where code cannot match names, the card
writer proposes source-cited links during card writing. `hiveingest.links.verify_proposed_link`
verifies that each `source` quote appears verbatim in the source text. During serving,
`resolve(..., query=...)` ranks outgoing links against the question. It also excludes
`links[].source` strings from `max_chars` so provenance quotes never evict neighbour cards.

Cards with only `related` keep working without changes. Cards may also carry an optional
`concept_kind` field as authoring metadata only. The retrieval selector index omits `concept_kind`.

On the assistant route, drafts reference verified shared card ids looked up in the corpus (never
invented). In the [deprecated `hive-gen` distillation stage](../reference/hive-gen.md#deprecated-model-stages),
`related` ids were also constrained in code to ids present in the input taxonomy. `promote()`
refuses any draft whose `related` or `links` targets do not resolve, or whose `kind` is invalid.

`sources` records provenance. A card that cannot say where its content came from cannot be checked.

A source can cite a [record](../reference/hive-serve.md#records) for an exact value. Put the
record id alone in `ref`:

```yaml
sources:
  - kind: record
    ref: widget/doc/bench-guide@v1.2#t4.r9
```

[`hivegen-citation-lint`](../reference/hive-gen.md#the-citation-lint) verifies these ids and flags
when a newer record version changed a cited element.

## Card size and source fan-in discipline

Concept cards stay focused and small so retrieval bundles remain legible and accurate:

- **40 KB card discipline:** Keep each concept card well below the default `MAX_CHARS` bundle
  budget of 40,000 characters (about 40 KB). Cards near or above that size crowd out neighbours
  during `resolve`.
  Split oversized cards into a parent hub card and focused child sub-concept cards.
- **6-document source fan-in cap:** `hive-ingest` applies a default soft cap of **6 substantive
  source documents** per concept card (`DEFAULT_MAX_SUBSTANTIVE_DOCS_PER_CARD = 6`). `place` and
  `plan-splits` emit a split plan above it. Multiple
  element citations into one document record count once. Stub or table-of-contents records strictly
  under 400 frontmatter-stripped body bytes do not count toward the cap.
- **Hub-and-child split planning:** If a concept card exceeds 6 substantive documents,
  `hiveingest plan-splits` emits a deterministic zero-ML **Hub + Child Sub-Concept Split Plan**.
  It uses transient in-RAM TF-IDF Ward bisection and writes zero embeddings to disk. `place` and
  `pending_changes` emit the same plan. The parent hub holds overview documents and lists child ids
  in `related:`. Each child card is named `<parent>--<slug>` and carries a `part_of` link to the
  hub.
- **Citation-lint warning above 8 documents:** `hivegen-citation-lint` emits a non-fatal `WARNING`
  for any concept card citing more than **8 substantive source documents**. Reviewers use that
  warning as a prompt to split dense cards.

## External visual assets

A card can reference external [visual assets](../reference/hive-serve.md#visual-assets) such as
flat diagrams, screenshots, or floorplans. Keep raw image binaries outside the corpus Git
repository under `ASSETS_DIR` so binaries never bloat git history. List asset ids as strings in
`assets:`, or as `asset` on a `sources:` entry. Each id is `shared/<path>` or
`clients/<client>/<path>`:

```yaml
assets:
  - shared/diagrams/bench-layout.png
sources:
  - kind: diagram
    asset: shared/figures/calibration-flow.webp
```

Cards stay text-only in git and in `get_card` by default. When `ASSETS_DIR` is set in `hive-serve`,
`get_card` appends a plain-text list of available, in-scope, non-held-back asset ids. Multimodal
assistants then inspect an image on demand with `get_asset` (verified PNG, JPEG, WebP, or GIF up
to 3.75 MiB).

## The index

Each corpus has a root `index.md` carrying `okf_version`, plus a per-product `index.md`. These are
generated rather than written by hand.

The root index is **the only place frontmatter version metadata belongs**. Individual cards do not
carry `okf_version`: the corpus has a format version, not each file.

## What the format does not have

No embeddings. No chunk boundaries. No scores or rankings. No database.

A corpus is a directory of text files, and every property Hive relies on is visible by reading
them. If Hive disappeared tomorrow the corpus would still be a well-organised, cross-referenced
knowledge base that a person could read.
