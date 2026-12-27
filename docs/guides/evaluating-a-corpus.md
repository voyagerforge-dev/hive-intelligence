# Evaluating a corpus

`hive-serve` ships two offline evaluation harnesses. Neither runs on the live serving path.

| Harness | Command | What it measures |
|---|---|---|
| Single-turn eval | `python -m hiveserve.run_eval <mode> <qa-set>` | Card recall (`progressive` vs `ceiling`), and `correct` and `grounded` verdicts against the judge's reference (see [section 1](#1-single-turn-evaluation-run_eval)) |
| Deep multi-turn eval | `hiveserve eval-deep <scenarios.jsonl>` | Multi-turn assistant conversations over live retrieval tools graded against verbatim raw sources |

Keep evaluation question sets inside your corpus repository, not in this engine repository.

## 1. Single-turn evaluation (`run_eval`)

Use `run_eval` to measure card selection and bundle grounding quickly across a labelled `.jsonl`
set under `EVAL_DIR` (or an explicit path).

```bash
CONCEPTS_DIR=/path/to/corpus/concepts \
CLIENTS_DIR=/path/to/corpus/clients \
EVAL_DIR=/path/to/corpus/eval \
BIFROST_BASE=https://your-gateway/v1 \
BIFROST_API_KEY=... \
uv run python -m hiveserve.run_eval progressive my_qa_set
```

- **Modes:** `progressive` asks `SELECT_MODEL` to pick cards from the index before resolving;
  `ceiling` skips selection and resolves the labelled `expected_card_ids` directly to measure the
  corpus upper bound.
- **Models:** Uses `SELECT_MODEL`, `ANSWER_MODEL`, and `JUDGE_MODEL` over `BIFROST_BASE`. Set
  `BIFROST_TEMPERATURE=omit` for models that reject a `temperature` parameter.
- **Judge reference:** The judge's REFERENCE is the union of the row's `expected_card_ids` and the
  exact card texts the answerer saw. Expected cards come first, with no duplicates and no
  truncation. Expected-only cards that are missing are omitted. `grounded` is therefore a model
  verdict against that union, not proof of support from the delivered bundle alone.
- **Scoring contract change:** On 2026-09-06 the reference changed from expected cards only to this
  union. `correct` and `grounded` scores from before that change are not comparable with later
  scores. Never put them in one comparison table. Identify the contract by the evaluated engine
  revision, not by the report date.
- **Client check:** If any row requires client cards, an invalid or empty `CLIENTS_DIR` refuses
  before calling any model.
- **Empty-model refusal:** If any role returns empty output on any row, `run_eval` writes
  `<OKF_DATA_DIR>/eval/report-<mode>-<set>.json`, names the failing role, and exits `1`. Silent
  empty responses never count as zero scores.

## 2. Multi-turn raw-source evaluation (`hiveserve eval-deep`)

Use `hiveserve eval-deep` (or `python -m hiveserve.deep_eval`) to run realistic multi-turn tool
conversations over live in-process `hive-serve` retrieval tools and grade answers directly against
verbatim raw source records. It detects hallucinations and surfaces `card_vs_raw_source_gaps`
where concept cards omit important source detail.

### Prerequisites

- `CONCEPTS_DIR` (required): concept cards directory. Refused if empty or missing.
- `RECORDS_DIR`: required when shared scenarios cite record IDs in `raw_source_refs`.
- `EVAL_DIR`: required only when passing a bare scenario set name instead of a file path.
- `ASSETS_DIR`: optional external image store; enables `get_asset` during the run.
- `CLIENTS_DIR`: optional; ignored unless you explicitly pass `--client <name>`.
- `ANTHROPIC_API_KEY`: required for Anthropic Messages API calls (never printed or logged).
- `ANTHROPIC_BASE_URL`: optional base URL (default `https://api.anthropic.com`).

### Run `eval-deep`

```bash
export CONCEPTS_DIR=/path/to/corpus/concepts
export RECORDS_DIR=/path/to/corpus/records
export ANTHROPIC_API_KEY=...

hiveserve eval-deep /path/to/corpus/eval/widget_deep.jsonl \
  --out ./eval-out/widget-core \
  --corpus-root /path/to/corpus \
  --max-spend 5.00 \
  --max-tool-calls-per-turn 8
```

Pass `--ids s1,s2` to run a subset, and `--answer-model` / `--judge-model` to override defaults
(`claude-sonnet-5-5` / `claude-opus-5-5`).

### Scenario pack format

Create `scenarios.jsonl` with one JSON object per line. Required fields: `id`, `title`, `turns`,
and `raw_source_refs`. Optional fields: `expected_facts`, `notes`, `expected_card_ids`,
`expected_asset_ids`, `rubric`, and `client`.

```json
{"id": "wc-01", "title": "Widget calibration retry limits", "turns": ["How do I configure calibration retries?", "Which queue holds failed jobs and what is the timeout?"], "raw_source_refs": ["widget/doc/calibration-guide@v1", "sources/widget/retry-limits.md"], "expected_facts": ["Default timeout is 30 seconds", "Failed jobs route to WID_RETRY_QUEUE"]}
```

Each entry in `raw_source_refs` is either a record ID (`<ns>/<kind>/<name>@<ver>[#<elem>]`) or a
safe relative file path under `--corpus-root`. Every ref is validated before the first model call
so missing records or escaping paths fail at zero spend.

Place an optional `suite_config.yaml` beside `scenarios.jsonl` (or pass `--suite-config`) to
override `corpus_name`, `system_prompt`, rubric `dimensions`, or per-model `prices`:

```yaml
corpus_name: "Widget Core"
system_prompt: |
  Verify exact parameters with retrieval tools before answering.
dimensions:
  - name: domain_boundary_accuracy
    description: "Distinguish standard configuration from custom extensions."
  - name: implementation_depth
    description: "Provide exact parameter keys, endpoints, tables, and steps."
  - name: raw_source_fidelity
    description: "Make zero claims that contradict raw source records."
prices:
  claude-sonnet-5-5: [2.0, 10.0]
  claude-opus-5-5: [4.0, 20.0]
```

Default rubric dimensions are `domain_boundary_accuracy`, `implementation_depth`,
`raw_source_fidelity`, `hallucinations`, and `card_vs_raw_source_gaps`.

### Safety, isolation, and cost controls

- **Strict `CLIENTS_DIR` isolation:** Without `--client`, `eval-deep` forces `clients_dir=None`
  even if `CLIENTS_DIR` is exported, refuses any scenario setting `client`, and rejects any
  `raw_source_refs` path under `clients/`. Pass `--client <name>` with `CLIENTS_DIR` set to
  evaluate one specific client scope.
- **Hard `--max-spend` USD circuit breaker (default `$10.00`):** Tracks cumulative input, prompt
  cache, and output token spend across assistant and judge calls using `MODEL_PRICES` (or
  `suite_config.yaml` overrides). Assistant turns enable Anthropic ephemeral prompt caching:
  cache writes cost `1.25x` input price; cache reads cost `0.05x` for `claude-sonnet-5-5` /
  `claude-opus-5-5` and `0.10x` for other models. Reaching `--max-spend` halts before the next
  call, writes outputs with `"budget_exceeded": true`, and exits `1`.
- **Tool-call cap (`--max-tool-calls-per-turn`, default `8`):** The assistant accesses live
  in-process retrieval tools (`list_concepts`, `find_concepts`, `get_card`, `resolve`,
  `find_db_objects`, `get_db_object`, `find_records`, `get_record`, plus `get_asset` when
  `ASSETS_DIR` is set). Hitting the cap instructs the assistant to answer from gathered evidence.
- **Unbiased judge inputs and strict failure handling:** The judge receives the full text of every
  opened `get_card`, `resolve`, and `get_db_object` result (other tool outputs truncate at 3,500
  chars with a `[truncated: shown N of M chars]` marker). Each dimension passes at score `>= 4`,
  and `overall_pass` requires all dimensions passing and zero hallucinations. Empty model replies
  or malformed judge JSON write all output files and exit `1`.

### Outputs

Each `eval-deep` run writes three files to `--out` (default `<OKF_DATA_DIR>/deep-eval/<set-name>`):

| File | Contents |
|---|---|
| `results.jsonl` | Per-scenario turns, full tool trace, opened cards/records/assets, judge scores, `hallucinations`, `card_vs_raw_source_gaps`, errors, and USD cost |
| `summary.json` | Pass rates, mean dimension scores, total hallucinations, gap counts by severity, isolation status, empty-role diagnostics, and token/USD ledger |
| `report.md` | Human-readable scorecard summarizing aggregate scores, per-scenario verdicts, gaps, and spend |

Next: see [Calibrating the semantic layer](calibrating-the-semantic-layer.md) if you plan to enable
an optional System One reranking model.
