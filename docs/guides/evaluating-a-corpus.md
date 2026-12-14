# Evaluating a corpus

`hive-serve` ships two offline evaluation harnesses. Neither runs on the serving path:

- **Single-turn card-bundle evaluation (`python -m hiveserve.run_eval`):** scores card selection,
  bundle hit rates, product/regime/client isolation, and single-turn answers against labelled card
  IDs. Use it as your fast isolation and regression gate. See
  [the evaluation harness reference](../reference/hive-serve.md#the-evaluation-harness).
- **Multi-turn raw-source evaluation (`hiveserve eval-deep` or `python -m hiveserve.deep_eval`):**
  runs multi-turn assistant conversations over live in-process `hive-serve` retrieval tools. It
  grades each complete transcript directly against verbatim raw source records. Use `eval-deep` to
  measure end-to-end retrieval accuracy, catch hallucinations against raw sources, and surface
  `card_vs_raw_source_gaps` where concept cards drop technical detail.

The rest of this guide walks through `hiveserve eval-deep`.

## Prerequisites

Set the corpus paths before you run an evaluation. Each setting matches
[Configuration](../reference/configuration.md#hive-serve):

- `CONCEPTS_DIR`: required directory of concept cards. The command refuses an unset, missing, or
  empty directory before any model call.
- `RECORDS_DIR`: required when scenarios cite record IDs in `raw_source_refs` during a shared-only
  run.
- `EVAL_DIR`: required only when you pass a bare scenario set name instead of a file path.
- `ASSETS_DIR`: optional external visual asset store. When set, the assistant can call `get_asset`.
- `CLIENTS_DIR`: optional client memory directory. Ignored (forced off, equivalent to
  `CLIENTS_DIR=""`) unless you pass `--client`.
- `ANTHROPIC_API_KEY`: required for live Anthropic Messages API runs. The harness never prints or
  logs this key.
- `ANTHROPIC_BASE_URL`: optional Messages API base URL. The default is `https://api.anthropic.com`.

## Run a deep evaluation

Pass a path to a `.jsonl` scenario pack, or a bare set name under `EVAL_DIR`:

```bash
export CONCEPTS_DIR=/path/to/corpus/concepts
export RECORDS_DIR=/path/to/corpus/sources
export CLIENTS_DIR=""
export ANTHROPIC_API_KEY=...

hiveserve eval-deep /path/to/corpus/eval/widget_deep.jsonl \
  --out ./eval-out/widget-core \
  --corpus-root /path/to/corpus \
  --max-spend 5.00
```

You can run the same command through the module entrypoint:

```bash
python -m hiveserve.deep_eval widget_deep \
  --out ./eval-out/widget-core \
  --max-spend 5.00 \
  --max-tool-calls-per-turn 8
```

Use `--ids s1,s2` to run a subset of scenarios, and `--answer-model` / `--judge-model` to choose
models. Every run writes fresh `results.jsonl`, `summary.json` and `report.md`, and one spend
total covers the whole run.

## Scenario pack format

### `scenarios.jsonl`

Put one JSON object per line. Each scenario requires `id`, `title`, `turns`, and
`raw_source_refs`. Optional fields are `expected_facts`, `notes`, `expected_card_ids`,
`expected_asset_ids`, `rubric`, and `client`.

```json
{"id": "wc-01", "title": "Widget calibration limits and retry queue", "turns": ["How do I configure calibration retries in Widget Core?", "Which queue holds failed calibration jobs, and what is the timeout default?"], "raw_source_refs": ["widget-core/doc/calibration-guide@v1", "sources/widget-core/retry-limits.md"], "expected_facts": ["Default timeout is 30 seconds", "Failed jobs route to WID_RETRY_QUEUE"], "notes": "Verify that base configuration limits are distinguished from custom queue handlers."}
```

Each item in `raw_source_refs` is either:

- **A record ID** (`<namespace>/<doc|mapping|table|diagram>/<name>@<version>[#<element>]`),
  resolved through `hivegen.records.Library`.
- **A safe relative file path** under `--corpus-root` (for example
  `sources/widget-core/retry-limits.md`). Absolute paths, backslashes, `..` segments, and symlinks
  that escape `--corpus-root` are refused before any model call.

All `raw_source_refs` are validated before the first model call so a missing record or invalid path
fails at zero spend.

### Optional `suite_config.yaml`

Place `suite_config.yaml` next to `scenarios.jsonl` (or pass `--suite-config <path>`) to customize
the corpus name, system prompt, rubric dimensions, or token pricing without changing engine code:

```yaml
corpus_name: "Acme ERP / Widget Core"
system_prompt: |
  You are a technical engineer answering questions from the Acme ERP knowledge base.
  Always verify parameters with retrieval tools before answering.
dimensions:
  - name: domain_boundary_accuracy
    description: "Distinguish standard Acme ERP configuration from custom extensions."
  - name: implementation_depth
    description: "Provide exact parameter keys, endpoints, tables, and steps."
  - name: raw_source_fidelity
    description: "Make zero claims that contradict the raw source records."
prices:
  claude-sonnet-5-5: [2.0, 10.0]
  claude-opus-5-5: [4.0, 20.0]
```

When `suite_config.yaml` is omitted, `eval-deep` uses generic defaults for the five rubric
dimensions: `domain_boundary_accuracy`, `implementation_depth`, `raw_source_fidelity`,
`hallucinations`, and `card_vs_raw_source_gaps`.

## Safety and isolation guards

### Strict `CLIENTS_DIR` isolation

By default (`--client` omitted), `eval-deep` runs in **shared-only mode**:

- `CLIENTS_DIR` is forced off (`clients_dir=None`), even if `CLIENTS_DIR` is exported in the
  environment.
- Any scenario with a non-null `client` field is refused before any model call.
- Any `raw_source_refs` file path under `<corpus-root>/clients` or under the configured
  `CLIENTS_DIR` (whatever its name) is refused before any model call.
- In-process retrieval tools (`find_concepts`, `get_card`, `resolve`, `find_records`, `get_record`,
  `get_asset`) cannot read client cards, client records, or client visual assets.

To evaluate one client's scope deliberately, pass `--client <name>` with `CLIENTS_DIR` set to an
existing directory. The harness locks all tool calls and raw-source reads to shared content plus
that exact client.

### Hard `--max-spend` USD circuit breaker

`eval-deep` tracks cumulative input, cache, and output token spend across every assistant call and
judge call. Before each scenario and before each model request, the tracker checks cumulative spend
against `--max-spend`.

Assistant calls use Anthropic ephemeral prompt caching, so multi-turn runs read earlier turns at
the cache-read rate. One-shot judge calls cache their system prompt. Built-in `MODEL_PRICES` set
default USD per 1M input/output rates: `claude-sonnet-5-5` `[2.0, 10.0]`, `claude-opus-5-5`
`[4.0, 20.0]`, `claude-sonnet-4-5` `[3.0, 15.0]`, `claude-opus-4-5` `[15.0, 75.0]`, and
`claude-haiku-4-5` `[0.8, 4.0]`. Override `prices` per model in `suite_config.yaml`. The
cache-read rate follows the model id: 0.05x input price for `claude-sonnet-5-5` and
`claude-opus-5-5`, and 0.10x for other models. Cache writes cost 1.25x input price.

When the cap is reached, the harness stops before the next call, writes `results.jsonl`,
`summary.json`, and `report.md` for all completed scenarios with `"budget_exceeded": true`, and
exits with status `1`.

### Tool-call caps

The assistant runs live in-process `hive-serve` retrieval tools (`list_concepts`, `find_concepts`,
`get_card`, `resolve`, `find_db_objects`, `get_db_object`, `find_records`, `get_record`, and
`get_asset` when `ASSETS_DIR` is set).

`--max-tool-calls-per-turn` (default `8`) caps tool calls in each user turn.

When the cap is reached, the harness returns a limit message to the assistant so it answers from the
evidence already retrieved instead of calling more tools.

### What the judge sees of opened cards

The judge gets the full text of every `get_card`, `resolve` and `get_db_object` result, exactly as
the assistant saw it. Other tool results are cut to 3,500 characters. Each cut result is labelled
`[truncated: shown N of M chars]`, where M is the real result length. The judge must not blame a
card for a detail that could sit in the cut part.

### Empty model roles and malformed judge JSON

A silent model failure is an absent measurement, not a low score:

- If the assistant returns an empty reply on any turn, or the judge returns an empty reply on any
  scenario, the harness records the role in `empty_model_roles`, persists all output files, prints
  a diagnostic naming the role, and exits with status `1`.
- An API failure is not retried unless it is a 429, a 5xx or a transport error. The harness stops
  that scenario's remaining turns, records the HTTP status and the provider's error message in
  `answer_error` or `judge_api_error`, and repeats the first message in `summary.json`
  (`model_errors`) and in the diagnostic.
- The harness does not call the judge for a scenario whose assistant reply was empty. That row has no
  verdict. It is left out of the mean scores and of the hallucination and gap totals, and it counts
  as a non-pass in the pass rates.
- If the assistant keeps requesting tools until the round limit for a turn, the turn is recorded as
  `rounds_exhausted`. That is not an empty reply: the scenario cannot pass, and the count appears
  in `summary.json`, but the run does not fail.
- The harness derives each dimension's `pass` (score of 4 or more), `hallucination_count` (the
  length of `hallucinations`) and `overall_pass` (all dimensions pass and no hallucinations) from
  the judge's scores and list. It does not trust the judge's own values for them.
- If the judge returns malformed or incomplete JSON, the harness records `judge_error`, marks the
  scenario `overall_pass: false` (never passing on an error), persists all output files, and exits
  with status `1`.

## Outputs

Each run writes three files to `--out` (or `<OKF_DATA_DIR>/deep-eval/<set-name>`):

| File | Contents |
|---|---|
| `results.jsonl` | One JSON object per scenario: turns, full tool trace, opened cards/records/assets, judge scores, `hallucinations`, `card_vs_raw_source_gaps`, errors, and USD cost |
| `summary.json` | Aggregate pass rates, per-dimension mean scores, total hallucinations, gap counts by severity (`high`, `medium`, `low`), isolation status, empty-role diagnostics, and token/USD ledger |
| `report.md` | Plain-English Markdown scorecard summarizing aggregate scores, per-scenario verdicts, hallucinations, `card_vs_raw_source_gaps`, and token spend |

For serving internals and the single-turn evaluation harness, see
[hive-serve reference](../reference/hive-serve.md#the-evaluation-harness).
