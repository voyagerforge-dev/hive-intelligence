"""Text embedding resident (`BAAI/bge-small-en-v1.5`, MIT, 384-dim CLS + L2 norm)."""

from __future__ import annotations

import asyncio
import gc
import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .models import EMBED, resolve_model_source

MODEL = EMBED.version
MAX_LENGTH = 512
DEFAULT_BATCH_SIZE = 32
MAX_BATCH_TEXTS = 256
MAX_TEXT_CHARS = 32_000
MAX_TOTAL_CHARS = 512_000


def l2_normalize(vector: Sequence[float]) -> list[float]:
    """Return an L2-normalized copy of `vector` (zero vectors remain zero)."""
    values = [float(x) for x in vector]
    norm = math.sqrt(sum(x * x for x in values))
    if norm <= 1e-12:
        return [0.0 for _ in values]
    inv = 1.0 / norm
    return [x * inv for x in values]


def l2_normalize_rows(rows: Sequence[Sequence[float]]) -> list[list[float]]:
    """L2-normalize every embedding vector in `rows`."""
    return [l2_normalize(row) for row in rows]


class TextEmbedder:
    """Lazy GPU/CPU text embedder managed by the GPU Arbiter."""

    name = "embed"

    def __init__(
        self,
        hub_cache: Path,
        need_mib: int = EMBED.vram_mib,
        *,
        model_id: str | None = None,
        device: str = "cuda",
        max_length: int = MAX_LENGTH,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ):
        self.hub_cache = hub_cache
        self.source, self.model_id = resolve_model_source(EMBED, model_id, hub_cache)
        self.need_mib = need_mib
        self.device = device
        self.max_length = max_length
        self.batch_size = max(1, batch_size)
        self._model: Any = None
        self._tokenizer: Any = None

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _load(self) -> None:
        import torch
        from transformers import AutoModel, AutoTokenizer

        dtype = torch.float16 if self.device.startswith("cuda") else torch.float32
        extra: dict[str, Any] = {}
        if not isinstance(self.source, Path):
            extra["cache_dir"] = str(self.hub_cache)
        tokenizer = AutoTokenizer.from_pretrained(self.source, **extra)
        model = AutoModel.from_pretrained(self.source, dtype=dtype, **extra).to(self.device).eval()
        self._tokenizer, self._model = tokenizer, model

    def _unload(self) -> None:
        import torch

        self._model = self._tokenizer = None
        # Collect reference cycles before clearing the CUDA allocator cache.
        gc.collect()
        if hasattr(torch, "cuda") and torch.cuda.is_available():
            torch.cuda.empty_cache()

    async def load(self) -> None:
        await asyncio.to_thread(self._load)

    async def unload(self) -> None:
        await asyncio.to_thread(self._unload)

    def _embed(self, texts: Sequence[str]) -> dict[str, Any]:
        import torch

        if self._model is None or self._tokenizer is None:
            raise RuntimeError("embed model is not loaded")

        embeddings: list[list[float]] = []
        with torch.inference_mode():
            for start in range(0, len(texts), self.batch_size):
                batch = list(texts[start : start + self.batch_size])
                encoded = self._tokenizer(
                    batch,
                    padding=True,
                    truncation=True,
                    max_length=self.max_length,
                    return_tensors="pt",
                )
                inputs = {k: v.to(self.device) for k, v in encoded.items()}
                outputs = self._model(**inputs)
                hidden = outputs.last_hidden_state if hasattr(outputs, "last_hidden_state") else (
                    outputs[0]
                )
                # BAAI/bge-small-en-v1.5 uses CLS token pooling followed by L2 normalization.
                cls_pooled = hidden[:, 0]
                raw_rows = cls_pooled.float().tolist()
                embeddings.extend(l2_normalize_rows(raw_rows))

        dim = len(embeddings[0]) if embeddings else 0
        return {"model": self.model_id, "dim": dim, "embeddings": embeddings}

    async def embed(self, texts: Sequence[str]) -> dict[str, Any]:
        return await asyncio.to_thread(self._embed, list(texts))
