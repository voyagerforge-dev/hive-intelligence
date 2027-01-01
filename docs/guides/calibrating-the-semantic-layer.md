# Calibrating the semantic layer

The [optional semantic layer](../reference/hive-serve.md#semantic-layer-optional-off-by-default)
stays off unless `TYPESAFE_API_KEY` is set. When enabled, it asks a System One model to judge each
shareable candidate card and reorders the deterministic candidate union by those scores using
`SYSTEMONE_RELEVANCE_FLOOR`. That floor ships as a conservative placeholder (`0.5`).

**Claim no retrieval quality for any model until `python -m hive.serve.calibrate` returns
`calibrated_gain` on your own held-out questions.**

## How the relevance floor works

`semantic.reorder` moves candidates scored at or above `SYSTEMONE_RELEVANCE_FLOOR` to the front
(highest score first) and leaves all remaining candidates behind them in deterministic order. It
never adds or drops cards.

- A floor too high leaves the model's ranking unused.
- A floor too low lets weak scores scramble working deterministic rankings and pushes judged
  shareable cards ahead of unjudged client or non-shareable cards.

This harness calibrates `SYSTEMONE_RELEVANCE_FLOOR` only (with facet routing as configured).
`SYSTEMONE_SUFFICIENCY_FLOOR` is not wired into serving yet.

## Prerequisites

1. **Key and model:** Set `TYPESAFE_API_KEY` and `SYSTEMONE_MODEL` in `.env` or your environment
   (never commit keys). Recording is the only step that calls the model.
2. **Corpus paths:** Set `CONCEPTS_DIR`, plus `CLIENTS_DIR` if any row selects or expects a client
   card. Missing required client paths refuse before any model call.
3. **Labelled question set:** JSONL rows with `question` and `expected_card_ids`, plus optional
   `id`, `client`, `product`, and `split` (`calibration` or `heldout`; omitted splits hash `id`
   50/50 unless `--heldout-fraction` is set). Each split needs at least **30 judged questions**;
   fewer returns `insufficient_data`.
4. **Data-sharing approval:** Recording uses the exact serving privacy projection: denylist-redacted
   query text plus `title` and `description` of cards attested `shareable: true`. No card bodies,
   client cards, card IDs, or caller identities leave the host.

## 1. Record judgments once

```bash
python -m hive.serve.calibrate <qa-set> --records .data/calibration/records.jsonl
```

`<qa-set>` is a set name under `EVAL_DIR` or a path to a `.jsonl` file. For each question, the
harness builds the exact `find_concepts` candidate union and sends one byte-bounded relevance
request (or as few as needed for wide unions).

- Standard output prints aggregate metrics only (no questions, card IDs, or client names).
- The `--records` file contains gold/candidate card IDs and scores (no question text), so treat it
  as private as your corpus. Before any paid call, `--records` verifies via `git` that the target
  path is either outside a Git worktree or ignored by Git; unignored in-repo paths or missing `git`
  are refused.

## 2. Replay as often as needed (free and offline)

```bash
python -m hive.serve.calibrate --replay .data/calibration/records.jsonl
```

Replay requires no key, no corpus, and no network calls. It reproduces the exact report and seeded
95% paired-bootstrap confidence interval (`--seed`, default `20260923`). `--records` is refused
with `--replay`.

## 3. Read the report and act on the verdict

The harness picks `chosen_floor` on the `calibration` split (ties prefer deterministic order, then
the highest floor) and evaluates it strictly on `heldout`.

Key fields: `model`, `queries`, `rows_without_gold_skipped`, `judged_queries`, `degraded_queries`,
`fallback_reasons`, `union_recall` (the recall ceiling any reranker faces),
`remote_calls_per_query`, `request_bytes_per_query`, `judge_wall_ms`, `sweep`, `chosen_floor`,
`configured_floor`, `heldout`, `verdict`, and `verdict_note`.

| Verdict | Meaning | Action |
|---|---|---|
| `calibrated_gain` | `chosen_floor` beat deterministic order on `heldout` with the full 95% CI above zero | Set `SYSTEMONE_RELEVANCE_FLOOR` to `chosen_floor`; for any model other than `jev-1.13.0`, add it to `SYSTEMONE_CALIBRATED_MODELS` |
| `no_calibrated_gain` | No floor beat deterministic order beyond noise | Leave the semantic layer off for this corpus |
| `insufficient_data` | Either split had fewer than 30 judged questions | Label more questions and record again |
| `degraded_trial` | Errors or an open circuit breaker degraded at least one read | Fix the outage and record a clean run |
| `no_judgments` | Zero reads were judged | Inspect `fallback_reasons` (missing `shareable: true`, bad key, or open breaker) |

Re-calibrate whenever your corpus, model version, `SYSTEMONE_KEYWORD_LIMIT`,
`SYSTEMONE_MAX_CANDIDATES`, or `FACET_TAXONOMY_PATH` changes.

## What has and has not been measured

- **Batching mechanics:** Verified end to end on public benchmark data (`SciFact` via BEIR with a
  local cross-encoder stand-in), confirming one batched request per read and demonstrating that
  the `0.5` placeholder floor can leave gains unused when a model's score distribution sits lower.
- **Jev retrieval quality:** Not calibrated in this repository. `jev-1.13.0` carries the engine's
  built-in compatibility posture only, not a retrieval-quality guarantee. Run `hive.serve.calibrate`
  on your own corpus and check for `calibrated_gain` before relying on it in production.
