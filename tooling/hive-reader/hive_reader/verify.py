"""NLI verification resident (`MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli`, MIT)."""

from __future__ import annotations

import asyncio
import gc
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .models import VERIFY, resolve_model_source

MODEL = VERIFY.version
MAX_LENGTH = 512
DEFAULT_BATCH_SIZE = 16
MAX_BATCH_PAIRS = 128
MAX_TEXT_CHARS = 32_000
MAX_TOTAL_CHARS = 512_000

_ENTAILMENT_LABELS = frozenset({"entailment", "entail", "entailed"})
_NEUTRAL_LABELS = frozenset({"neutral"})
_CONTRADICTION_LABELS = frozenset({"contradiction", "contradict", "contradicted"})
_NOT_ENTAILMENT_LABELS = frozenset({"not_entailment", "non_entailment", "not_entailed"})


def softmax(logits: Sequence[float]) -> list[float]:
    """Numerically stable softmax over a sequence of logits."""
    if not logits:
        raise ValueError("cannot compute softmax of an empty logit sequence")
    values = [float(x) for x in logits]
    top = max(values)
    exps = [math.exp(x - top) for x in values]
    total = sum(exps)
    return [value / total for value in exps]


def _normalize_label(label: str) -> str:
    return label.strip().casefold().replace("-", "_").replace(" ", "_")


def _label_for_index(id2label: Mapping[int | str, str], index: int) -> str:
    if index in id2label:
        return str(id2label[index])
    key = str(index)
    if key in id2label:
        return str(id2label[key])
    raise ValueError(f"model id2label is missing index {index}: {dict(id2label)!r}")


def map_nli_logits(
    logits: Sequence[float],
    id2label: Mapping[int | str, str],
) -> dict[str, float]:
    """Convert raw NLI logits into calibrated `{entailment, neutral, contradiction}` scores.

    Reads class positions dynamically from `id2label` (case-insensitive) and supports both
    3-class MNLI models and 2-class `entailment` / `not_entailment` models.
    """
    probs = softmax(logits)
    entailment: float | None = None
    neutral: float | None = None
    contradiction: float | None = None
    not_entailment: float | None = None

    for idx, prob in enumerate(probs):
        normalized = _normalize_label(_label_for_index(id2label, idx))
        if normalized in _ENTAILMENT_LABELS:
            entailment = prob
        elif normalized in _NEUTRAL_LABELS:
            neutral = prob
        elif normalized in _CONTRADICTION_LABELS:
            contradiction = prob
        elif normalized in _NOT_ENTAILMENT_LABELS:
            not_entailment = prob

    if entailment is not None and neutral is not None and contradiction is not None:
        return {
            "entailment": entailment,
            "neutral": neutral,
            "contradiction": contradiction,
        }
    if entailment is not None and not_entailment is not None and len(probs) == 2:
        return {
            "entailment": entailment,
            "neutral": 0.0,
            "contradiction": not_entailment,
        }
    raise ValueError(
        f"unsupported NLI id2label mapping for {len(probs)} logits: {dict(id2label)!r}"
    )


class TextVerifier:
    """Lazy GPU/CPU NLI sequence-classification verifier managed by the GPU Arbiter."""

    name = "verify"

    def __init__(
        self,
        hub_cache: Path,
        need_mib: int = VERIFY.vram_mib,
        *,
        model_id: str | None = None,
        device: str = "cuda",
        max_length: int = MAX_LENGTH,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ):
        self.hub_cache = hub_cache
        self.source, self.model_id = resolve_model_source(VERIFY, model_id, hub_cache)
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
        from transformers import AutoModelForSequenceClassification, AutoTokenizer

        dtype = torch.float16 if self.device.startswith("cuda") else torch.float32
        extra: dict[str, Any] = {}
        if not isinstance(self.source, Path):
            extra["cache_dir"] = str(self.hub_cache)
        tokenizer = AutoTokenizer.from_pretrained(self.source, **extra)
        model = (
            AutoModelForSequenceClassification.from_pretrained(
                self.source, dtype=dtype, **extra
            )
            .to(self.device)
            .eval()
        )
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

    def _verify(self, pairs: Sequence[tuple[str, str]]) -> dict[str, Any]:
        import torch

        if self._model is None or self._tokenizer is None:
            raise RuntimeError("verify model is not loaded")

        id2label = getattr(getattr(self._model, "config", None), "id2label", None)
        if not isinstance(id2label, Mapping):
            raise RuntimeError("verify model is missing config.id2label")

        scores: list[dict[str, float]] = []
        with torch.inference_mode():
            for start in range(0, len(pairs), self.batch_size):
                batch = pairs[start : start + self.batch_size]
                premises = [premise for premise, _ in batch]
                hypotheses = [hypothesis for _, hypothesis in batch]
                encoded = self._tokenizer(
                    premises,
                    hypotheses,
                    padding=True,
                    truncation=True,
                    max_length=self.max_length,
                    return_tensors="pt",
                )
                inputs = {k: v.to(self.device) for k, v in encoded.items()}
                outputs = self._model(**inputs)
                logits_rows = outputs.logits.float().tolist()
                for row in logits_rows:
                    scores.append(map_nli_logits(row, id2label))

        return {"model": self.model_id, "scores": scores}

    async def verify(self, pairs: Sequence[tuple[str, str]]) -> dict[str, Any]:
        return await asyncio.to_thread(self._verify, list(pairs))
