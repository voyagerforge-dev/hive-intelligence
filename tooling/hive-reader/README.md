# hive-reader

`hive-reader` is a self-hosted HTTP service that reads documents and pictures for
[`hive-ingest`](../../docs/reference/hive-ingest.md) (`--reader-url`). It runs beside
`docling-serve` and exposes one versioned API for document conversion, picture classification,
layout detection, table extraction, and text-position reading.

This service runs from its container image rather than as a PyPI package so heavy GPU libraries
(PyTorch, Transformers, vLLM) stay out of `vf-hive-ingest` and `vf-hive-serve`.

| Part | Model | Pinned commit | Runs |
|---|---|---|---|
| Documents | `docling-serve` | separate container | called over the shared Docker network |
| Picture or decoration | `openai/clip-vit-large-patch14-336` (float16) | `ce19dc9` | in the app process |
| Layout | `PaddlePaddle/PP-DocLayoutV3_safetensors` | `e4f489d` | in the app process |
| Tables and text positions | `PaddlePaddle/PaddleOCR-VL-1.6` (0.9B, Apache 2.0) | `7eb299a` | vLLM 0.35.0 child process in the same container |
| Text embeddings | `BAAI/bge-small-en-v1.5` (MIT, 384-dim) | `5c38ec7` | in the app process |
| NLI verification | `MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli` (MIT) | `6f5cf0a` | in the app process |

`hive_reader/models.py` holds the full Hugging Face commit hashes. `Dockerfile` pins the vLLM
base image by digest. The service does not download files at run time: `fetch-models` writes the
pinned snapshots into the `models` volume once, `serve` runs in Hugging Face offline mode, and
`serve` refuses to start if any pinned file is missing.

## API, version 1

When the API key file exists, every route except `GET /health` requires the `X-Api-Key` header.
Upload pictures as the multipart form field `file` in any format Pillow reads. Transparent images
are composited onto a white background before reading.

| Route | Response |
|---|---|
| `GET /health` | `{status, gpu_resident}`. No API key required. |
| `GET /capabilities` | `{api_version: "1", features: {docling, clip, paddleocr_vl, embed, verify}, versions: {docling, clip, paddleocr_vl, layout, embed, verify}, endpoints, device}`. `features.docling` is `false` and `versions.docling` is `null` when `docling-serve` does not answer. |
| `POST /v1/read/file` | Proxies `docling-serve`'s `POST /v1/convert/file` with all form fields. Accepts the document as `file` or `files`. Defaults `to_formats` to `json`, so `document.json_content` contains the `DoclingDocument`. |
| `POST /v1/picture/classify` | `{label: content\|decoration, probabilities: {content, decoration}, kind_hint, model}`. Zero-shot CLIP over 9 content and 8 decoration prompts, scored by log-mean-exp per class. `kind_hint` is the kind of the closest prompt: `screenshot`, `table`, `diagram`, `chart`, `form`, `logo`, `icon`, or `photo`. |
| `POST /v1/picture/table` | `{tables: [{num_rows, num_cols, cells}], layout_regions, finish_reason, model}`. PP-DocLayoutV3 locates each `table` region; its unmasked crop goes to PaddleOCR-VL-1.6 with `Table Recognition:` and `max_tokens` 4096. The OTSL output becomes a compact table grid whose first non-banner row is flagged `column_header`. |
| `POST /v1/picture/positions` | `{layout_regions, spans: [{text, polygon}], finish_reason, model}`. Runs PaddleOCR-VL-1.6 `Spotting:` on the full picture. Each polygon has four `[x, y]` corners on a 0-1000 scale of the picture width and height. |
| `POST /v1/picture/read` | `{tables, spans, layout_regions, finish_reason, model}` from one layout pass. |
| `POST /v1/text/embed` | Request `{texts: [str, ...]}` (1 to 256 items). Response `{model, dim, embeddings: [[float, ...], ...]}` with CLS pooling and L2 normalization. |
| `POST /v1/text/verify` | Request `{pairs: [{premise, hypothesis}, ...]}` (1 to 128 pairs). Response `{model, scores: [{entailment, neutral, contradiction}, ...]}` mapped from `model.config.id2label`. Only a 3-class entailment, neutral, contradiction model is accepted. |

Table `cells` follow the compact Docling cell shape: sorted by `(row, col)`, each with `row`,
`col`, and `text`, plus `row_span`, `col_span`, and `column_header` only when they differ from
`1`, `1`, and `false`. `layout_regions` are `{label, score, box: [x1, y1, x2, y2]}` in picture
pixels, in the layout model's reading order.

`finish_reason` is `stop` when every model call completed normally, `length` when a call reached
its token limit, and `repetition` when the repetition guard stopped a looping answer
(`hive_reader/guard.py`). `/v1/picture/table` skips the VLM and returns `stop` when the layout
detector finds no table; `/v1/picture/positions` and `/v1/picture/read` always run `Spotting:`.

Error status codes:

- `401`: missing or wrong `X-Api-Key`.
- `413`: uploaded picture exceeds `HIVE_READER_MAX_PICTURE_BYTES` (default 40 MiB).
- `422`: upload is not a readable picture or form field `file` is missing.
- `502`: `docling-serve` is unreachable.
- `503` with `Retry-After`: the GPU did not have enough free memory within `HIVE_READER_GPU_WAIT_SECONDS` (default 120 s).
- `503` without `Retry-After`: vLLM failed to start or did not answer.

## Shared GPU memory rules

`hive-reader` is designed to share a 12 GiB NVIDIA GPU with `docling-serve` and other local
workloads (`hive_reader/gpu.py`):

1. One request uses the GPU at a time.
2. The awake VLM runs alone in `hive-reader`: CLIP, layout, embed, and verify unload before vLLM
   wakes. The non-VLM residents can stay loaded together.
3. Every model unloads after `HIVE_READER_IDLE_UNLOAD_SECONDS` (default 15 s) of idle time. CLIP,
   layout, embed, and verify unload from the card; vLLM sleeps at level 1 and moves its weights to
   host memory.
4. Before loading or waking a model, the arbiter checks free GPU memory through NVML and waits
   until enough memory is free. If memory stays below the threshold past the wait timeout, the
   service returns `503` rather than pushing another process out of memory. An unreadable GPU
   counts as full.

Reference memory footprint on a 12 GiB GPU, per process:

| Component | GPU memory |
|---|---|
| `hive-reader` CUDA context | ~374 MiB |
| CLIP ViT-L/14-336 (fp16), loaded and after a picture | ~840 MiB above context |
| PP-DocLayoutV3, after a picture | ~1,040 MiB above context |
| BGE-small-en-v1.5 (fp16), text embeddings (`HIVE_READER_EMBED_NEED_MIB=500`) | ~350 MiB above context |
| DeBERTa-v3-base NLI (fp16), verification (`HIVE_READER_VERIFY_NEED_MIB=850`) | ~650 MiB above context |
| vLLM asleep (level 1) | ~356 MiB |
| vLLM awake at `--gpu-memory-utilization 0.35`, after Spotting and a table | ~3,490 MiB |
| vLLM peak during initial startup profiling (once per container start) | ~4,530 MiB |

With these defaults, `hive-reader` peaks at about 3.9 GiB with the VLM awake (4.5 GiB during
initial startup) and about 2.5 GiB with CLIP and the layout model loaded. Set the per-model
thresholds with `HIVE_READER_*_NEED_MIB` in `hive_reader/settings.py`.

At a `0.35` memory utilization cap, vLLM starts with `--max-num-batched-tokens 8192` and
`--max-num-seqs 2` so activations leave room for the KV cache on a 12 GiB GPU.

## Run locally with Docker Compose

You need Docker with the NVIDIA Container Toolkit on a Linux host with a CUDA GPU.

1. Copy the example environment and Compose files in `tooling/hive-reader/`:
   ```bash
   cp .env.example .env
   cp compose.example.yml compose.yml
   mkdir -p secrets
   ```
2. Edit `.env` to set `HIVE_READER_BIND_ADDRESS` (keep `127.0.0.1` or a private network address)
   and adjust `HIVE_READER_VLM_GPU_MEMORY_UTILIZATION` for your GPU.
3. Build the image and download the pinned model snapshots once (requires internet access, about
   3.6 GiB):
   ```bash
   docker compose build
   docker compose run --rm hive-reader fetch-models
   ```
4. Start the services and verify capabilities:
   ```bash
   docker compose up -d
   curl http://127.0.0.1:5002/capabilities
   ```
5. Point `hive-ingest` at the service with `--reader-url http://127.0.0.1:5002`.

To require an API key, write the key to `./secrets/api-key` (readable by container UID 1001, for
example mode `0444`), recreate the container with `docker compose up -d --force-recreate`, and
pass `--reader-api-key-file` to `hive-ingest`.

To update a model, update its commit hash in `hive_reader/models.py`, rebuild the image, and run
`docker compose run --rm hive-reader fetch-models` before restarting.

### Shutdown and cleanup

`compose.example.yml` sets `init: true` and `stop_grace_period: 10s`. Docker sends the stop signal
through `tini`, and `hive-reader` stops its vLLM child process before exiting so no GPU process
outlives the container.

Stop the stack with `docker compose down`. Remove cached model snapshots with
`docker volume rm hive-reader_models`.

## Tests

Unit tests cover the HTTP API contract, OTSL table parsing, Spotting polygon parsing, repetition
guard, and GPU arbiter rules using in-memory stand-ins. They require no GPU and no model weights:

```bash
pip install -r requirements-test.txt
pytest -v
```
