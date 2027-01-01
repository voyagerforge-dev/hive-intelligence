# Cards

A card is a Markdown file with YAML frontmatter. This format is **OKF** (Open Knowledge Format).
It is independent of Hive: any text editor, Git diff tool, or search script can read a corpus
without a running server.

## Card anatomy

```markdown
---
type: concept
title: Widget Calibration Routine
description: How a widget is calibrated after assembly, including default tolerance
  and recalibration interval.
product: widget
platform: bench
tags: [calibration, tolerance]
links:
  - to: widget/db/tables/WIDGET_REGISTRY
    kind: stored_in
    source: "Calibration limits are stored in WIDGET_REGISTRY."
related:
  - widget/assembly-process
sources:
  - kind: record
    ref: widget/doc/bench-guide@v1.2#t4.r9
assets:
  - shared/diagrams/bench-layout.png
---

## Overview

A widget is calibrated after assembly and before sealing...
```

### IDs come from file paths

A card has no `id` field in frontmatter. Its ID is its relative path under `concepts/` or the
corpus root without `.md`:

- `concepts/widget/calibration-routine.md` -> `widget/calibration-routine`
- `concepts/widget/db/tables/ORDERS.md` -> `widget/db/tables/ORDERS`
- `clients/alpha/memory/calibration-override.md` -> `clients/alpha/memory/calibration-override`

The filesystem guarantees uniqueness. Renaming a file changes its ID so stale links break loudly.

## The five card types

| `type` | Directory | Purpose |
|---|---|---|
| `concept` | `concepts/<product>/` | One shared idea, procedure, or rule explained once |
| `correction` | `concepts/<product>/corrections/` | Approved overlay amending an outdated concept without rewriting it |
| `dbobject` | `concepts/<product>/db/` | Deterministic database object (`hive dbparse`) or API record (`hive apispec`) |
| `memory` | `clients/<client>/memory/` | Durable site-specific deviation or operational note for one client |
| `issue` | `clients/<client>/issues/` | Recorded incident and resolution at one client |

`dbobject` cards stay out of the main concept index so large schemas do not drown out prose cards.
Assistants search them on demand with `find_db_objects`.

## Card lifecycle and status

Every card carries a `status` field. On the active workflow, assistants file drafts (`status: draft`)
through the [Hive App connector](../reference/hive-app.md#file-notes-through-an-assistant).
Reviewers approve or decline them, and approved cards publish to Git with `status: approved`.
In local `drafts/` directories, `hive.gen.promote.promote()` moves only `status: approved` cards
that pass validation.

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
    accTitle: Card status transitions from draft to served or superseded
    accDescr: Cards start as draft. Reviewers approve them to become current and served, or decline them in Notes. Newer cards supersede older ones rather than deleting history.
    direction TB
    state "draft · Needs review" as draft
    state "approved · Current and served" as approved
    state "superseded · Replaced in history" as superseded
    state "retired · Ended" as retired

    [*] --> draft: assistant files draft
    draft --> approved: reviewer approves and publishes
    approved --> superseded: newer card sets supersedes
    approved --> retired: retirement approved
```

Optional ISO date headers `since` (inclusive) and `until` (exclusive) bound when a note applies.
Search skips project notes that are `draft`, `pending`, or outside their date window. It also skips
every shared card that is `superseded` or `retired`, and reading such a card by its ID
[names the current one](../reference/hive-serve.md#replaced-and-retired-cards).

### Corrections apply only when approved

A `correction` card sets `corrects: <target-card-id>`. When `resolve` loads the target card, it
automatically attaches every `status: approved` correction targeting it. Any other status is inert.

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
    accDescr: resolver.corrections_by_target attaches a correction card to its target bundle only when status is approved. Any other status is ignored.
    c[("Correction card<br/>corrects: widget/calibration-routine")] --> q{"status: approved?"}
    q -->|yes| y["Attached automatically<br/>in resolve bundle"]
    q -->|no| n["Inert · ignored<br/>by resolver"]
    classDef gate fill:#fbeecf,stroke:#b7791f,color:#1f2a1f
    classDef model fill:#ece6f8,stroke:#6b4fbb,stroke-dasharray:6 4,color:#1f2a1f
    classDef store fill:#e3ebf3,stroke:#3b5b7e,color:#1f2a1f
    classDef boundary fill:#f7e1dc,stroke:#a63d2f,stroke-width:3px,color:#1f2a1f
    classDef actor fill:#eeeeee,stroke:#6b7280,color:#1f2a1f
    class c store
```

The original card is never overwritten, preserving a full Git audit trail of what changed and why.

## Facets

Facets narrow retrieval without splitting the repository:

| Facet | Meaning |
|---|---|
| `product` | Top-level product namespace. Products have zero cross-product edges. |
| `platform` | Target platform or runtime environment. |
| `regime` | Operating regime or configuration mode. |
| `version` | Release or version the card describes. |
| `client` | Derived strictly from `clients/<client>/` path, never trusted from frontmatter. |

## Light ontology: seven typed link kinds

Cards declare typed `links:` (each with `to`, `kind`, and optional `source` quote), legacy untyped
`related:` IDs, or both. `kind` must come from the closed 7-value vocabulary in
`src/hive/gen/links.py`:

| `kind` | Meaning |
|---|---|
| `stored_in` | Schema or table card that persists this concept |
| `exposed_by` | Operation or procedure card that exposes this concept |
| `configured_by` | Configuration card that controls this concept |
| `diagnosed_by` | Troubleshooting card that diagnoses failures in this concept |
| `contradicts` | Card stating an opposing rule or exception |
| `part_of` | Broader parent hub concept card |
| `needs` | Prerequisite concept card |

`promote()` and validators reject unknown link kinds and broken targets. Cards may also include
optional `concept_kind` as authoring metadata (ignored by the search index).

## Citations and record IDs

Every card should record provenance in `sources:`. To cite an exact extracted source element, use
`kind: record` with the bare record ID as `ref`:

```yaml
sources:
  - kind: record
    ref: widget/doc/bench-guide@v1.2#t4.r9
```

Run [`hive cards citation-lint`](../reference/hive-gen.md#the-citation-lint) to verify every cited
record ID resolves and to flag when a newer record version changed the cited element.

## Card-size discipline and source fan-in cap

Keep cards focused on one concept and well under `hive serve`'s default `MAX_CHARS` (`40000`
characters, roughly 40 KB for a resolved bundle). Oversized cards crowd out linked neighbours and
corrections in `resolve`.

Avoid stuffing too many source documents into one concept card:

- **`hive ingest plan-splits`** enforces a default cap of **6** substantive source documents per
  card (documents of at least 400 frontmatter-stripped body bytes) and proposes
  hub-and-child splits linked with `part_of`.
- **`hive cards citation-lint`** emits a non-fatal `WARNING` when any concept card cites more than
  **8** substantive document records.

## External visual assets

Keep binary images (PNG, JPEG, WebP, GIF) out of Git. Store them in an external `ASSETS_DIR` tree
and reference their IDs (`shared/<path>` or `clients/<client>/<path>`) in `assets:` or on a
`sources:` entry's `asset:` field. `get_card` remains text-only and appends a plain-text list of
available in-scope asset IDs when `ASSETS_DIR` is configured. Multimodal assistants inspect images
on demand with `get_asset`.

## Root and product indexes

`hive index generate` generates the root `index.md` and per-product `index.md`. The root
`index.md` is the **only** file that carries `okf_version`; individual cards never carry a format
version header.
