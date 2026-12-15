"""The pinned model snapshots this service runs, each pinned to one Hugging Face commit.

The service never downloads at run time: `fetch-models` puts each pinned snapshot into the
model volume once, and `serve` runs with Hugging Face offline mode and refuses to start while
a snapshot is missing. Changing a model means changing its commit here and fetching again.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class PinnedModel:
    key: str
    repo: str
    commit: str
    # Only these files are fetched; the repositories also carry weights for other
    # frameworks that the service never reads.
    files: tuple[str, ...]
    # Free GPU memory (MiB) required before loading or waking this model.
    vram_mib: int

    @property
    def version(self) -> str:
        return f"{self.repo}@{self.commit}"

    def snapshot(self, hub_cache: Path) -> Path:
        return hub_cache / f"models--{self.repo.replace('/', '--')}" / "snapshots" / self.commit


CLIP = PinnedModel(
    key="clip",
    repo="openai/clip-vit-large-patch14-336",
    commit="ce19dc912ca5cd21c8a653c79e251e808ccabcd1",
    files=(
        "config.json",
        "preprocessor_config.json",
        "pytorch_model.bin",
        "special_tokens_map.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "vocab.json",
        "merges.txt",
    ),
    vram_mib=900,
)

LAYOUT = PinnedModel(
    key="layout",
    repo="PaddlePaddle/PP-DocLayoutV3_safetensors",
    commit="e4f489dc536556fc1be02b973ba06756e0d4a2ac",
    files=("config.json", "model.safetensors", "preprocessor_config.json"),
    vram_mib=1100,
)

PADDLEOCR_VL = PinnedModel(
    key="paddleocr_vl",
    repo="PaddlePaddle/PaddleOCR-VL-1.6",
    commit="7eb299a0d1cc8368566523e2f75a2aea95033bb5",
    files=(
        "added_tokens.json",
        "chat_template.jinja",
        "config.json",
        "configuration_paddleocr_vl.py",
        "generation_config.json",
        "image_processing_paddleocr_vl.py",
        "model.safetensors",
        "modeling_paddleocr_vl.py",
        "preprocessor_config.json",
        "processing_paddleocr_vl.py",
        "processor_config.json",
        "special_tokens_map.json",
        "tokenizer.json",
        "tokenizer.model",
        "tokenizer_config.json",
    ),
    vram_mib=3200,
)

EMBED = PinnedModel(
    key="embed",
    repo="BAAI/bge-small-en-v1.5",
    commit="5c38ec7c405ec4b44b94cc5a9bb96e735b38267a",
    files=(
        "config.json",
        "model.safetensors",
        "special_tokens_map.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "vocab.txt",
    ),
    vram_mib=500,
)

VERIFY = PinnedModel(
    key="verify",
    repo="MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli",
    commit="6f5cf0a2b59cabb106aca4c287eed12e357e90eb",
    files=(
        "added_tokens.json",
        "config.json",
        "model.safetensors",
        "special_tokens_map.json",
        "spm.model",
        "tokenizer.json",
        "tokenizer_config.json",
    ),
    vram_mib=850,
)

ALL = (CLIP, LAYOUT, PADDLEOCR_VL, EMBED, VERIFY)


def uses_pinned_default(pinned: PinnedModel, configured: str | None) -> bool:
    """True when `configured` selects the default pinned model snapshot."""
    if not configured or not configured.strip():
        return True
    cleaned = configured.strip()
    return cleaned in (pinned.repo, pinned.version)


def resolve_model_source(
    pinned: PinnedModel,
    configured: str | None,
    hub_cache: Path,
) -> tuple[Path | str, str]:
    """Return `(load_source, reported_model_id)` for a pinned or overridden model."""
    if uses_pinned_default(pinned, configured):
        return pinned.snapshot(hub_cache), pinned.version
    assert configured is not None
    cleaned = configured.strip()
    candidate = Path(cleaned)
    if candidate.is_dir():
        return candidate, cleaned
    return cleaned, cleaned


def missing(
    hub_cache: Path,
    *,
    embed_model: str | None = None,
    verify_model: str | None = None,
) -> list[str]:
    """Each required pinned file not in the volume, as `repo@commit/file`."""
    overrides = {"embed": embed_model, "verify": verify_model}
    absent: list[str] = []
    for model in ALL:
        configured = overrides.get(model.key)
        if not uses_pinned_default(model, configured):
            assert configured is not None
            cleaned = configured.strip()
            if (cleaned.startswith("/") or cleaned.startswith(".")) and not Path(cleaned).is_dir():
                absent.append(cleaned)
            continue
        for name in model.files:
            if not (model.snapshot(hub_cache) / name).is_file():
                absent.append(f"{model.version}/{name}")
    return absent


def fetch(hub_cache: Path) -> None:
    from huggingface_hub import hf_hub_download

    for model in ALL:
        for name in model.files:
            hf_hub_download(model.repo, name, revision=model.commit, cache_dir=hub_cache)
