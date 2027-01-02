# Configuration

Jobs with settings read them from the environment or a local `.env` file. The commented examples
are `examples/serve.env.example`, `examples/app.env.example` and `examples/gen.env.example`. Each
job's `config.py` (or `hive_reader/settings.py`) is authoritative.
`hive dbparse`, `hive apispec`, `hive ingest`, `hive learn`, `hive store` and `hive recipes` have no
settings file. They take CLI flags and read the few environment variables listed below, which must be
exported.

For deprecated package settings (`hive-prep`, `hive-author`, `hive-zendesk`, and deprecated
`hive-gen` model stages), see [Deprecated packages](../deprecated.md).

## Legacy variable names

Several env vars keep historical names so upgrades do not silently start with defaults:

- `BIFROST_BASE` / `BIFROST_API_KEY`: any OpenAI-compatible model gateway (eval / conflict judge).
- `OKF_DATA_DIR` / `OKF_DEFAULT_OWNER`: Hive scratch dir and default ledger owner (not OKF format).
- `SYSTEMONE_*` settings in `hive serve` and `hive-gen` accept legacy `JEV_*` aliases (except
  `SYSTEMONE_CALIBRATED_MODELS` and `SYSTEMONE_BATCH_MAX_BYTES`); `SYSTEMONE_*` wins if both are set.

## hive serve

| Variable | Default | Notes |
|---|---|---|
| `CONCEPTS_DIR` | empty | **Required.** Concept cards directory; startup refuses if unset or missing |
| `CORPUS_DIR` | empty | Optional corpus repository folder; when set, startup needs a [`corpus-manifest.yaml`](hive-corpus.md#the-manifest-and-the-schema-number) with a supported schema there |
| `CLIENTS_DIR` | empty | Optional client cards and client records; empty disables client scope cleanly, a path that is not a directory refuses at startup |
| `RECORDS_DIR` | empty | Optional shared records (`<product>/` folders); invalid or empty tree refuses at startup |
| `INDEX_PATH` | empty | Optional [search index](hive-serve.md#search-index) written by `hive index build`; empty searches the folders, a path that names no file refuses at startup |
| `ASSETS_DIR` | empty | Optional external image dir; must be disjoint from corpus/records dirs |
| `SKILLS_DIR` | empty | Optional corpus skills served over MCP ([Skills](hive-serve.md#skills)); empty is off, a missing dir or a skill that fails a check refuses at startup |
| `EVAL_DIR` | empty | Labelled eval sets for `run_eval`, `eval-deep`, and `hive.serve.calibrate` |
| `LEDGER_DSN` | empty | **Required** under `TOOL_PROFILE=full`; ignored under `TOOL_PROFILE=retrieval` |
| `OKF_DATA_DIR` | `./.data` | Scratch output for `run_eval` and `eval-deep` reports |
| `HOST` / `PORT` | `127.0.0.1` / `8000` | Loopback default; keep behind an authenticating TLS proxy |
| `TRANSPORT` | `stdio` | `stdio` or HTTP via `hive serve --http` |
| `TOOL_PROFILE` | `full` | `full` (18 tools + Postgres) or `retrieval` (8 read-only tools, no DB); invalid refuses |
| `IDENTITY_HEADER` | `x-forwarded-email` | Trusted (not verified) header setting ledger `owner` |
| `OKF_DEFAULT_OWNER` | `local-operator` | Ledger owner when no identity header is present |
| `MAX_CARDS` / `MAX_CHARS` / `RESOLVE_DEPTH` | `8` / `40000` / `1` | `resolve` bundle caps and default link depth (`MAX_CHARS` also pages `get_record`) |
| `BIFROST_BASE` / `BIFROST_API_KEY` | empty | Model gateway for single-turn `run_eval` only (never used by serving) |
| `SELECT_MODEL` / `ANSWER_MODEL` / `JUDGE_MODEL` | `deepseek/deepseek-v4-flash` / `...pro` / `...pro` | `run_eval` models only |
| `BIFROST_TIMEOUT_S` / `BIFROST_TEMPERATURE` | `300` / empty (`0`) | `run_eval` only; set `omit` for models rejecting `temperature` |
| `TYPESAFE_API_KEY` | empty | Master switch for optional System One semantic layer (empty = completely off) |
| `SYSTEMONE_MODEL` | `jev-1.13.0` | Opaque model ID; non-default IDs require `SYSTEMONE_CALIBRATED_MODELS` |
| `FACET_TAXONOMY_PATH` | empty | Closed facet YAML for query routing; empty disables facet arm |
| `SYSTEMONE_QUERY_DENYLIST` | empty | Comma-separated client names redacted from free-text queries before egress |
| `SYSTEMONE_TIMEOUT_S` | `30` | Per-request timeout |
| `SYSTEMONE_KEYWORD_LIMIT` / `SYSTEMONE_MAX_CANDIDATES` | `40` / `60` | Keyword arm width and candidate union cap |
| `SYSTEMONE_BATCH_MAX_BYTES` | `64000` | Max UTF-8 JSON bytes per relevance request (minimum `1024`) |
| `SYSTEMONE_RELEVANCE_FLOOR` / `SYSTEMONE_SUFFICIENCY_FLOOR` / `SYSTEMONE_CONFIDENCE_FLOOR` | `0.5` / `0.5` / `0.6` | Calibratable placeholder thresholds |
| `SYSTEMONE_CACHE_TTL_S` | `300` | Judgment cache TTL |
| `SYSTEMONE_BREAKER_THRESHOLD` / `SYSTEMONE_BREAKER_COOLDOWN_S` | `5` / `30` | Circuit breaker consecutive failure cap and cool-down |
| `SYSTEMONE_CALIBRATED_MODELS` | empty | Comma-separated model IDs declared calibrated on held-out data |

`hive eval-deep` additionally reads `ANTHROPIC_API_KEY` and optional `ANTHROPIC_BASE_URL`
(default `https://api.anthropic.com`).

### `CONCEPTS_DIR` has no default

Since `0.7.0`, neither `CONCEPTS_DIR` nor `CLIENTS_DIR` defaults to a relative path like
`../../concepts`. Relative defaults depend on the working directory and silently served arbitrary
Markdown files. `CONCEPTS_DIR` now refuses at startup when unset or not a directory, while empty
`CLIENTS_DIR` explicitly means client memory and client records are off. A `CLIENTS_DIR` that is set
but is not a directory also refuses at startup.

## hive ingest

No `config.py` or env example. Pass paths and reader URLs as CLI flags (`--jobs-dir`,
`--reader-url`, `--reader-api-key-file`); only these environment variables are read:

| Variable | Default | Notes |
|---|---|---|
| `CORPUS_STORE_DIR` | unset | Optional [corpus store](#corpus_store_dir); jobs then live in `<store>/data/ingest-runs/` |
| `HIVE_INGEST_TYPESAFE_API_KEY` | unset | Jev key for `hive ingest`, the only source of it (does **not** read `TYPESAFE_API_KEY`); see [The Jev key](hive-ingest.md#the-jev-key) |
| `XDG_STATE_HOME` | unset | Sets default `--jobs-dir` to `$XDG_STATE_HOME/hive-ingest/jobs` when absolute |
| `SSL_CERT_FILE` | unset | Optional private CA bundle for `--reader-url` or `--docling-url` |

## hive-reader

Standalone GPU container (`tooling/hive-reader/hive_reader/settings.py` and `.env.example`):

| Variable | Default | Notes |
|---|---|---|
| `HIVE_READER_BIND_ADDRESS` | `127.0.0.1` | Host bind address in `compose.example.yml` (port `5002`) |
| `HIVE_READER_API_KEY_FILE` | `/run/hive-reader-secrets/api-key` | Required `X-Api-Key` secret; absent or empty disables auth |
| `HIVE_READER_DOCLING_URL` | `http://docling:5001` | Upstream `docling-serve` endpoint |
| `HIVE_READER_HUB_CACHE` | `/models/hub` | Offline Hugging Face model cache volume; empty means the default |
| `HIVE_READER_MAX_PICTURE_BYTES` | `41943040` (40 MiB) | Max picture upload size (`413` above limit) |
| `HIVE_READER_IDLE_UNLOAD_SECONDS` | `15` | Seconds idle before unloading GPU models |
| `HIVE_READER_GPU_WAIT_SECONDS` | `120` | Max wait for free GPU memory before `503` |
| `HIVE_READER_CLIP_NEED_MIB` / `HIVE_READER_LAYOUT_NEED_MIB` | `900` / `1100` | Free VRAM (MiB) required to load CLIP or layout model |
| `HIVE_READER_EMBED_NEED_MIB` / `HIVE_READER_VERIFY_NEED_MIB` | `500` / `850` | Free VRAM (MiB) required to load text embedder or NLI verifier |
| `HIVE_READER_VLM_NEED_MIB` / `HIVE_READER_VLM_START_NEED_MIB` | `3200` / `4600` | Free VRAM (MiB) required to wake or start PaddleOCR-VL |
| `HIVE_READER_VLM_PORT` | `8118` | Local vLLM server port inside container |
| `HIVE_READER_VLM_GPU_MEMORY_UTILIZATION` | `0.35` | vLLM GPU memory fraction |
| `HIVE_READER_VLM_START_TIMEOUT_SECONDS` | `300` | Startup timeout for vLLM child process |

## hive app

All variables use the `HIVE_APP_` prefix (`src/hive/app/config.py`):

| Variable | Default | Notes |
|---|---|---|
| `HIVE_APP_DATABASE_DSN` | required | Postgres DSN (owner for `init-db`/`restore`, runtime role for `serve`/`send-digests`, `BYPASSRLS` reader for `backup`) |
| `HIVE_APP_PUBLIC_ORIGIN` | required | Public HTTPS origin without path or query |
| `HIVE_APP_CONCEPTS_DIR` | empty | Concept cards the app searches and shows ([Serve the Hive's corpus](hive-app.md#serve-the-hives-corpus)); empty serves review only |
| `HIVE_APP_CLIENTS_DIR` / `HIVE_APP_RECORDS_DIR` / `HIVE_APP_ASSETS_DIR` | empty | Optional client cards, shared records and pictures, as `CLIENTS_DIR`, `RECORDS_DIR` and `ASSETS_DIR` under [hive serve](#hive-serve). A project's [request recipes](request-recipes.md) live in `clients/<slug>/requests/` |
| `HIVE_APP_SKILLS_DIR` | empty | Optional corpus skills served beside the app's own `author-a-course`, `contribute` and `review` |
| `HIVE_APP_INDEX_PATH` / `HIVE_APP_CORPUS_DIR` | empty | Optional search index and corpus repository folder, as `INDEX_PATH` and `CORPUS_DIR` under [hive serve](#hive-serve) |
| `HIVE_APP_MAX_CARDS` / `HIVE_APP_MAX_CHARS` | `8` / `40000` | Bounds on one `resolve` answer |
| `HIVE_APP_OIDC_ISSUER` / `HIVE_APP_OIDC_CLIENT_ID` / `HIVE_APP_OIDC_CLIENT_SECRET` | required | Confidential OIDC web client settings |
| `HIVE_APP_OIDC_GROUP_CLAIM` / `HIVE_APP_ADMIN_GROUP` | `groups` / required | ID token group claim and Settings admin group |
| `HIVE_APP_SESSION_SECRET` / `HIVE_APP_SESSION_SECONDS` | required (`>= 32` chars) / `3600` | Shared across replicas (`300` to `86400` s) |
| `HIVE_APP_CONNECTOR_ENCRYPTION_KEY` | unset | Dedicated Fernet key enabling Hive OAuth on `/mcp` |
| `HIVE_APP_CONNECTOR_PROXY_SECRET` | unset | Shared secret (`>= 32` chars) enabling trusted-proxy auth on `/mcp` |
| `HIVE_APP_CONNECTOR_CLIENT_METADATA_IDS` | `[]` | JSON array of trusted HTTPS client metadata URLs |
| `HIVE_APP_PUBLICATION_OUTBOX` | unset | Absolute outbox directory |
| `HIVE_APP_PUBLICATION_REPOSITORY` / `HIVE_APP_PUBLICATION_TOKEN` | unset | GitHub `owner/repo` and repo-scoped PR token |
| `HIVE_APP_PUBLICATION_EXPORT` | unset | Absolute [export folder](hive-app.md#export-folder) that Hive App writes. Set at most one of the outbox, the repository and the export folder |
| `HIVE_APP_LEGACY_PROJECT_SLUGS` / `HIVE_APP_LEGACY_CORRECTION_PROJECTS` | `[]` / `{}` | Legacy connector error disclosure list and product-to-project map |
| `HIVE_APP_SMTP_HOST` / `_PORT` / `_TLS` / `_USERNAME` / `_PASSWORD` / `_FROM`, and `HIVE_APP_DIGEST_TIMEZONE` | unset (`starttls`) | Daily reviewer digest mail settings (unset disables digests) |
| `HIVE_APP_BACKUP_DIR` / `HIVE_APP_BACKUP_KEY` | unset / required for backup | Absolute backup dir and dedicated Fernet key (never given to `serve`) |

## hive-gen

Active script and library settings (see [Deprecated packages](../deprecated.md#hive-gen-model-stages)
for legacy distillation variables):

| Variable | Default | Notes |
|---|---|---|
| `CARD_BASE_URL` | `/card` | Base path written to `resource` by `hive cards conformance-pass` and `hive cards memory-from-issue` (keep relative so cards stay domain-portable) |
| `ISSUE_AUTHOR` | empty | Populates `submitted_by` in `hive cards memory-from-issue` |
| `CORPUS_PROFILE` | empty | Path to `corpus-profile.yaml` (domain vocabulary shipped with corpus) |
| `TYPESAFE_API_KEY` / `FACET_TAXONOMY_PATH` | empty | Both required to enable `hive cards facet-pass` |
| `SYSTEMONE_MODEL` / `SYSTEMONE_TIMEOUT_S` / `SYSTEMONE_CONFIDENCE_FLOOR` / `SYSTEMONE_CALIBRATED_MODELS` | `jev-1.13.0` / `30` / `0.6` / empty | `hive cards facet-pass` System One controls |
| `BIFROST_BASE` / `BIFROST_API_KEY` / `BIFROST_TEMPERATURE` / `CONFLICT_MODEL` | empty / `minimax/minimax-m3` | Read from environment by `hive cards memory-conflict-score` and `hive cards pr-conflict-gate` (fail-safe on error) |

## hive apispec and hive dbparse

Neither job has `config.py` or an env example. Pass all inputs on the command line; the only
environment setting is `CORPUS_STORE_DIR`, which also gives `--out` its default. See
[API specifications](hive-ingest.md#api-specifications) and
[Database schemas](hive-ingest.md#database-schemas).

## hive corpus

| Variable | Default | Notes |
|---|---|---|
| `CORPUS_DIR` | empty | The corpus repository folder for [`hive corpus`](hive-corpus.md); `--root` overrides it. Neither set refuses |

The other rules come from files in the corpus, not from the environment.

## CORPUS_STORE_DIR

An optional folder outside Git for the files that Hive generates: records with their rows,
database cards and manifests, and ingest run logs. `hive ingest`, `hive dbparse` and
`hive apispec` write there, and `hive store` keeps dated snapshots of it. See
[Corpus store](corpus-store.md) for the layout and the commands.

- Unset, these jobs write where their flags say, as for a corpus kept in Git.
- Set, the value must name a folder that exists and is not inside a Git work tree. An empty,
  missing or wrong value refuses with a message that names `CORPUS_STORE_DIR`.
- `hive store` needs it and refuses when it is unset. So does `hive index build` when `--snapshot`
  is a name and not a path.
- No command reads it from a `.env` file, and `hive serve` and Hive App do not read it.

## Where the corpus is

The corpus (`CORPUS_DIR`, `CONCEPTS_DIR`, `CLIENTS_DIR`, `RECORDS_DIR`, `ASSETS_DIR`, `SKILLS_DIR`, `EVAL_DIR`,
`CARD_CORPUS_ROOT`, and the `HIVE_APP_` forms of these) is kept apart from this engine, in the operator's own
storage: a Git repository, plus a [corpus store](#corpus_store_dir) if you use one. Nothing derives a corpus path
by walking up from `__file__`, and no env example may hold a personal home-directory path.

The deprecated `hive-prep` has one exception: its `CORPUS_ROOT` is a corpus-profile lookup hint that
nothing validates, and it must be exported to have any effect. It is not `CARD_CORPUS_ROOT`. See
[hive-prep](../deprecated.md#hive-prep).

Every consumer validates its corpus path at the point of use and refuses an unset, empty, or
missing directory naming the setting. `Path("")` resolves to `Path(".")` (the working directory),
so empty values are checked explicitly before touching `pathlib`. Where a setting is optional
(`CORPUS_DIR` for serving, `CLIENTS_DIR`, `RECORDS_DIR`, `ASSETS_DIR`, `SKILLS_DIR`), empty means **off** at the shared boundary, never
the working directory. Emptiness checks count real items (for example loaded cards via
`load_index`, not raw `*.md` files that could be `index.md` alone).
