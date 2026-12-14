# hive-reader

`hive-reader` is a self-hosted HTTP service that reads documents and pictures for
[`hive-ingest`](hive-ingest.md) (`--reader-url`). It runs beside `docling-serve` and exposes one
versioned API for document conversion, picture classification, layout detection, table extraction,
and text-position reading.

`hive-reader` runs from its container image in `tooling/hive-reader/` rather than as a PyPI
package. Heavy GPU dependencies (PyTorch, Transformers, vLLM) stay out of `vf-hive-ingest` and
`vf-hive-serve`. See also [tooling/hive-reader/README.md](../../tooling/hive-reader/README.md).

## Pinned models

`hive_reader/models.py` stores the full Hugging Face commit hashes. `Dockerfile` pins the vLLM
base image by digest.

| Part | Model | Pinned commit | Runs |
|---|---|---|---|
| Documents | `docling-serve` | separate container | called over the shared Docker network |
| Picture or decoration | `openai/clip-vit-large-patch14-336` (float16) | `ce19dc9` | in the app process |
| Layout | `PaddlePaddle/PP-DocLayoutV3_safetensors` | `e4f489d` | in the app process |
| Tables and text positions | `PaddlePaddle/PaddleOCR-VL-1.6` (0.9B, Apache 2.0) | `7eb299a` | vLLM 0.35.0 child process in the same container |

The service downloads no files at run time. `fetch-models` writes the pinned snapshots into the
`models` volume once. `serve` runs in Hugging Face offline mode and refuses to start if any pinned
file is missing.

## HTTP API, version 1

When the API key file exists, every route except `GET /health` requires the `X-Api-Key` header.
Upload pictures in the multipart form field `file` in any format Pillow reads. Transparent images
composite onto a white background before reading.

| Route | Response |
|---|---|
| `GET /health` | `{status, gpu_resident}`. No API key required. |
| `GET /capabilities` | `{api_version: "1", features: {docling, clip, paddleocr_vl}, versions: {docling, clip, paddleocr_vl, layout}, device}`. `features.docling` is `false` and `versions.docling` is `null` when `docling-serve` does not answer. |
| `POST /v1/read/file` | Proxies `docling-serve` `POST /v1/convert/file` with all form fields. Accepts `file` or `files`. Defaults `to_formats` to `json`, returning the `DoclingDocument` in `document.json_content`. |
| `POST /v1/picture/classify` | `{label: content\|decoration, probabilities: {content, decoration}, kind_hint, model}`. Zero-shot CLIP over 9 content and 8 decoration prompts, scored by log-mean-exp per class. `kind_hint` is `screenshot`, `table`, `diagram`, `chart`, `form`, `logo`, `icon`, or `photo`. |
| `POST /v1/picture/table` | `{tables: [{num_rows, num_cols, cells}], layout_regions, finish_reason, model}`. PP-DocLayoutV3 locates each `table` region. PaddleOCR-VL-1.6 reads each crop with `Table Recognition:` (`max_tokens` 4096). OTSL output becomes a compact sorted `(row, col)` grid with `column_header` on the first non-banner row. |
| `POST /v1/picture/positions` | `{layout_regions, spans: [{text, polygon}], finish_reason, model}`. Runs PaddleOCR-VL-1.6 `Spotting:` on the full picture. Each polygon has four `[x, y]` corners on a 0 to 1000 scale. |
| `POST /v1/picture/read` | `{tables, spans, layout_regions, finish_reason, model}` from one layout pass. |

`finish_reason` is `stop` when every model call completes normally, `length` when a call hits its
token limit, or `repetition` when `hive_reader/guard.py` stops a looping answer. `hive-ingest`
accepts only `finish_reason == "stop"` and falls back to Docling OCR on `length` or `repetition`.

### Error status codes

- `401`: missing or wrong `X-Api-Key`.
- `413`: upload exceeds `HIVE_READER_MAX_PICTURE_BYTES` (default 40 MiB).
- `422`: upload is not a readable picture, or form field `file` is missing.
- `502`: `docling-serve` is unreachable.
- `503` with `Retry-After`: free GPU memory stayed below threshold past `HIVE_READER_GPU_WAIT_SECONDS` (default 120 s).
- `503` without `Retry-After`: vLLM failed to start or did not answer.

## Shared GPU memory arbitration

`hive-reader` is built to share a 12 GiB CUDA GPU with `docling-serve` and other workloads
(`hive_reader/gpu.py`):

1. Only one request uses the GPU at a time.
2. When the VLM wakes, CLIP and the layout model unload first. CLIP and the layout model can stay
   resident together.
3. Every model unloads after `HIVE_READER_IDLE_UNLOAD_SECONDS` (default 15 s) of idle time. CLIP
   and the layout model unload from VRAM; vLLM sleeps at level 1 in host memory.
4. Before loading or waking any model, the arbiter checks free VRAM through NVML. If memory stays
   below the model's `HIVE_READER_*_NEED_MIB` threshold past `HIVE_READER_GPU_WAIT_SECONDS`, the
   service returns `503` instead of causing out-of-memory failures. An unreadable GPU counts as
   full.

## Local setup with Docker Compose

You need Docker with the NVIDIA Container Toolkit on a Linux host with a CUDA GPU.

1. Copy the example files in `tooling/hive-reader/`:
   ```bash
   cp .env.example .env
   cp compose.example.yml compose.yml
   mkdir -p secrets
   ```
2. Edit `.env` to set `HIVE_READER_BIND_ADDRESS` (keep `127.0.0.1` or a private address) and tune
   `HIVE_READER_VLM_GPU_MEMORY_UTILIZATION` for your GPU.
3. Build the image and download the pinned model snapshots once:
   ```bash
   docker compose build
   docker compose run --rm hive-reader fetch-models
   ```
4. Start the stack and check capabilities:
   ```bash
   docker compose up -d
   curl http://127.0.0.1:5002/capabilities
   ```
5. Pass `--reader-url http://127.0.0.1:5002` to `hiveingest`.

To require an API key, write the key to `./secrets/api-key` (readable by container UID 1001).
Recreate the container with `docker compose up -d --force-recreate`, then pass
`--reader-api-key-file` to `hiveingest`.

## Configuration and tests

See [configuration](configuration.md#hive-reader) for all `HIVE_READER_*` environment variables.

Unit tests in `tooling/hive-reader/tests/` cover the HTTP API, OTSL table parsing, Spotting
polygon parsing, the repetition guard, and GPU arbitration using in-memory stand-ins. They require
no GPU and no model weights:

```bash
pip install -r requirements-test.txt
pytest -v
```
