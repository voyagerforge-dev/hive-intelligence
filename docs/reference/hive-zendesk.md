# hive-zendesk

> **Deprecated.** `hive-zendesk` (`vf-hive-zendesk`) is deprecated and planned for removal in a
> later release. It remains in the published engine group for existing consumers; new setups
> should omit it. The supported channel is to connect Zendesk or any other tool to your AI assistant
> and have consultants file notes through the
> [Hive App connector](hive-app.md#file-notes-through-an-assistant), where reviewers approve them.

Closed support tickets to client-scoped issue cards. Package `hivezendesk`, CLI `hivezendesk`.

Narrative version: [issue journal](../guides/issue-journal.md).

## What an issue card is, and is not

An issue card is **not** a knowledge card. The concept corpus already explains how the product
behaves; restating that per ticket would duplicate it thousands of times and dilute retrieval.

An entry records three things:

- **what happened** at this client, in one sentence
- **how it closed**, in one sentence
- **where**: a module, plus `related` links to the concept cards that explain the behaviour

Its job is to make someone *aware* that an area has bitten this client before. The explanation
lives in the card it points at. An entry is an awareness flag, never a root cause.

## Modes

```bash
hivezendesk <mode> --client <key> --customers <path> \
  --clients-dir <path> --concepts-dir <path> --state-dir <path> [--dry-run]
```

| Mode | Does |
|---|---|
| `backfill` | first run, over available history |
| `incremental` | since the last recorded cursor |
| `rebuild` | reshape cards already staged on R2, for example after a prompt change |
| `relink` | recompute `related` links only, no distillation |

Other options: `--force`, `--limit`, `--workers`, `--batch-size`, `--model`.

**`--dry-run` writes nothing and calls no model, in any mode.** A real backfill is one model call
per entry. Size it first. See [`run.py`, the modes](#runpy-the-modes).

## Two models, two jobs

The **distiller** writes the prose. The **reranker** chooses the concept links. Configured
separately (`DISTILL_MODEL`, `RERANK_MODEL`), because linking is a different task from summarising
and is measured separately.

## Modules

| Module | Purpose |
|---|---|
| `fetch.py` | connector client, GET only. Raises at the page cap rather than truncating silently |
| `gate.py` | deterministic pre-model gate: is this ticket worth distilling at all |
| `scrub.py` | strip personal data before the model; `leaks()` afterwards reports kinds, never values |
| `distill.py` | ticket thread to entry, for `backfill` and `incremental` |
| `reshape.py` | existing staged card to entry, for `rebuild`; supports batching |
| `relink.py` | lexical shortlist then model rerank, producing `related`, the product facet and `linked_by` |
| `emit.py` | render and write cards. Idempotent, never overwrites an approved card |
| `verify.py` | per-card gate and per-run count reconciliation |
| `fm.py` | frontmatter parsing that survives `---` appearing inside a value |
| `r2.py` | read staged cards from object storage |
| `rebuild.py` | orchestrate the staged path: index, concurrent reshape, write |
| `state.py` | per-client cursors for incremental runs |
| `orgs.py` | client key to ticket-system organisation ids, from `customers.yaml` |
| `model.py` | `Ticket`, `IssueCard`, `RunReport`, `RunError` |
| `llm.py` | chat client with defensive JSON extraction |
| `config.py` | typed settings |
| `profile.py` | the corpus profile's `linking` section: default product, and the words that mark an entry |
| `run_record.py` | atomic `.hive-tickets.run.json` generation records per client |
| `run.py` | CLI orchestration |

Connector and Bifrost requests send `User-Agent: hivezendesk/<version>`, where `<version>` comes
from the installed `vf-hive-zendesk` distribution rather than a separately maintained literal.

## Safety properties

**The ticket system is read-only.** All access is GET through a connector. The tool never writes
back.

**Personal data is handled on both sides.** Scrubbed before the model, asserted after. A hit
**quarantines that one card and continues**, rather than aborting a long run.
`leaks()` returns kinds and never values, because its output lands in logs and run reports.

**Identifier detection is structural, not a digit count.** The scrubber validates an identifier's
internal structure, including a check digit where the format has one. A bare digit-length match
flagged ordinary domain identifiers such as container, wave and item numbers, and withheld
legitimate cards.

> Patterns are tuned to specific identifier formats. **Check they match your data before a first
> real run.** A scrubber that matches nothing offers no protection and does not say so.

**Closed tickets are immutable**, so a ticket already carded is never re-fetched or re-distilled.
That is what makes replaying a window cheap.

**Counts must reconcile** at end of run: everything fetched must be accounted for as emitted,
skipped, preserved, cached, held or failed. A run that cannot account for every ticket fails.

**Approved cards are never overwritten** unless `--force` is passed.

## Internals

Module-level detail for linking, verification and run modes.

### Why linking is a separate stage

The distiller has **never seen the corpus**. Card ids it invents resolve a small fraction of the
time, so cards are emitted with `related: []` and linked afterwards.

`relink.py` builds a **TF-IDF shortlist** over the concept corpus, hands the model that shortlist,
and lets it **decline**. Three properties follow:

- A link can only ever be a real card id, because the shortlist is built from ids that exist.
- Declining is a valid answer, so a ticket with no good match gets no link rather than a wrong one.
- The IDF weighting is what stops every ticket linking to whichever concept has the most common
  vocabulary.

`apply_links` writes the chosen ids back into frontmatter. `product_of` and `product_vocabulary`
derive the product facet from the corpus profile rather than from the ticket.

### The product facet, and why it is stricter than linking

Leaving the corpus's default product **requires positive evidence in the entry's own words**, not
in the card it linked to. The marker vocabulary comes from the corpus profile, so it is
corpus-specific rather than baked in.

That rule exists because the obvious approach failed in a specific way: inferring the product from
the chosen link filed a ticket titled "Application is down" under the wrong product entirely,
because the best-matching card happened to belong to it.

> **A wrong facet is worse than a wrong link.** Selection filters on product, so an entry stamped
> with the wrong one is *invisible* to the consultant who needs it. A wrong link is merely noise in
> a bundle someone reads.

`product_vocabulary` returns `None` when the corpus profile defines no vocabulary at all, which is
treated as "do not attempt the inference" rather than as an empty allowlist.

### `verify.py`, the gate

**Any failure raises rather than warning.** `verify_card` checks each card against the known card
ids and the issue record; `verify_run` checks the run as a whole.

The reason it is hard: a long backfill that half-succeeds is worse than one that
refuses, because the partial result looks like a complete one and nothing downstream can tell.

### `run.py`, the modes

| Mode | Does | Model calls |
|---|---|---|
| `backfill` | cursor-based ingest (first run starts from epoch when no cursor exists) | distil, then link |
| `incremental` | same cursor-based ingest path, recorded as `incremental` in `.hive-tickets.run.json` | distil, then link |
| `rebuild` | reshape cards already staged on R2, then relink unlinked cards (also requires `--state-dir`) | reshape (batched), then rerank |
| `relink` | re-run linking only, against the current corpus (`--customers` and `--state-dir` not required) | rerank only |

**Every mode calls a model** unless `--dry-run` is passed. `rebuild` skips the per-ticket fetch and
the distillation, not the reshape; `relink` skips the distillation, not the rerank that chooses the
links.

`rebuild` is not an offline mode. It still pulls each org's ticket list once, so every entry gets a
real closed date and subject, and `CONNECTOR_BASE` is refused at startup if unset. What it avoids is
the per-ticket fetch and re-distilling each thread.

`--dry-run` never writes and never calls a model, in any mode, which is how a run is sized and
costed before any money is spent. `backfill`, `incremental` and `rebuild` fetch and gate and stop
before the model stage. `relink` runs the lexical shortlist - local, free - and stops before the
rerank, so it issues no request and a costing run needs no working gateway credentials.

What a dry `relink` reports is the bill, not the outcome. `shortlisted=` is exactly the number of
rerank calls the real run would make; `linked=` and `declined=` stay 0 because those are the model's
answers and the model was never asked. `no_shortlist=` is exact either way: an entry the lexical
pass offers nothing for is retracted without any model call. `cleared=` counts only those
retractions, which makes it a floor rather than an exact figure: a real run also retracts the stale
links of an entry the model declines, and a dry run cannot know a decline without asking.

`--limit` is applied **before** counting, so the verification reflects what was actually requested.
Applying it afterwards would make every limited run fail its own count check.

`rebuild` and `relink` exist because the two model stages fail independently. A bad linking pass is
repairable without re-distilling, which is the expensive half.

### Support ticket run records

Backfill, incremental ingestion and rebuild atomically replace `.hive-tickets.run.json` beside
`clients/<client>/issues/*.md`. Each project gets its own version 1 record with UTC start and
finish times, input source and mode, number of organizations and items processed, actual card
writes, outcome and failure counts. A handled ticket failure or privacy hold makes the run
`partial`; a fatal generation error records `failed` and keeps the original error. Ticket IDs,
text, credentials and raw error messages are not copied into the record. Dry runs and the
standalone relink command do not write generation records. A record is never a reason to stop
card generation: a symlinked project tree is written through, and a project name or clients
directory that cannot name a record location skips that record with a logged warning, as does a
record write error.

## Tests

Tests use injected fakes, mocked HTTP, and a loopback HTTP server for the installed CLI's
User-Agent regression (`tests/test_user_agent_cli.py`). No external services or live models are
required. Use `uv run pytest --collect-only -q` in `tooling/hive-zendesk/` for the current inventory
rather than a count written down here.

## Configuration

See [configuration](configuration.md#hive-zendesk).

`CONNECTOR_BASE` and `DISTILL_MODEL` have **no default** and are validated at startup. The second
matters more than it looks: an environment that silently fails to load its `.env` would otherwise
distil an entire run with an unintended model, and the cards would carry no record of it.

## Known limits

**Link precision depends on the reranker.** A frontier model produced more precise links than a
cheap reranker in the measured comparison. The residual failure has a consistent shape: a card in
the right functional area that does not explain the specific mechanism.

**The reranker is not fully deterministic.** Re-running can produce different links for
near-identical entries. Requests are sent at temperature 0 by default. A model that rejects the
field, such as `claude-sonnet-5-5`, needs `BIFROST_TEMPERATURE=omit`.

**Some entries carry no link at all, by choice.** A wrong reference misleads more than a missing
one helps.

**Closed tickets only, with lag.** If your ticket system closes on a delay, a monthly run must look
back further than a month or it will skip tickets.

**Truncation is silent at the source.** A capped API response looks exactly like a complete one.
The connector client raises `RunError` at the threshold set by `CAP_WARN_RATIO` and
`CONNECTOR_PAGE_CAP`; narrow the `since` window instead of treating those results as complete.

## Remaining limitations

These limitations remain relevant to existing consumers, not commitments to new feature work.
See the [support policy](../../SUPPORT.md#what-is-not-supported-from-this-repository).

- **`incremental` has never run against live data.** Corpora built so far went through `rebuild`.
  Dry-run, then `--limit 5`, before anything runs unattended.
- **Stamp the model from the response, not from configuration.** A gateway returns the resolved
  upstream model; without reading it, a card distilled during a fallback claims to be something it
  is not.
- **Distiller fallback on transport failure only.** A single-box model backend fails identically for
  every call and takes a whole batch with it. Falling back on a bad *answer* would be worse than
  failing.
- **A golden set and a precision gate.** Precision is not observable at runtime; measuring it needs
  labels. Freeze a few dozen entries with confirmed links and score them each run.
- **Domain review.** Structural properties are verified by tests. Whether the summaries are *true*
  is not, and no test can tell you.
