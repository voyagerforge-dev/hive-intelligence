"""Picture or decoration, by zero-shot CLIP ViT-L/14-336 in float16.

Each class is a set of plain-language prompts. A class's score is the log-mean-exp of its
prompts' logits, which does not change with how many prompts a class has (9 against 8 here),
and the two class scores go through a softmax. On a held-out set of 122 document pictures
this scored 98/98 right at a probability of 0.90 or more, with no training labels.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from pathlib import Path
from typing import Any

from PIL import Image

from .models import CLIP

# (prompt, kind_hint). The kind of the single closest prompt is the picture's kind_hint.
CONTENT = (
    ("a screenshot of software user interface", "screenshot"),
    ("a screenshot of a web application or enterprise software screen", "screenshot"),
    ("a data table, spreadsheet, or grid of rows and columns", "table"),
    ("a technical flowchart, architecture diagram, or process diagram", "diagram"),
    ("a chart, graph, or plot with data", "chart"),
    ("a shipping label, barcode label, or document form with fields", "form"),
    ("a mobile app screen or handheld barcode scanner interface", "screenshot"),
    ("a software ui button, configuration tile, or status counter widget", "screenshot"),
    ("a wireframe, screen mockup, or code snippet screenshot", "screenshot"),
)
DECORATION = (
    ("a company logo or brand mark", "logo"),
    ("a decorative icon, clip art, or small graphic symbol", "icon"),
    ("a decorative banner, divider, header bar, or background graphic", "icon"),
    ("a stock photograph or real-world photograph", "photo"),
    ("a slide number badge or circular section number ornament", "icon"),
    ("a decorative geometric ornament or bullet graphic", "icon"),
    ("a photograph of people, an office, a warehouse, or shipping crates", "photo"),
    ("a product photo of a physical handheld device or hardware", "photo"),
)
PROMPT_SET = hashlib.sha256(
    json.dumps({"content": CONTENT, "decoration": DECORATION}).encode()
).hexdigest()[:12]
MODEL = f"{CLIP.version} prompts={PROMPT_SET}"


def _lme(logits: list[float]) -> float:
    top = max(logits)
    return top + math.log(sum(math.exp(x - top) for x in logits) / len(logits))


def decide(logits: list[float]) -> dict[str, Any]:
    """The answer for one picture from its logits against CONTENT then DECORATION."""
    content = _lme(logits[: len(CONTENT)])
    decoration = _lme(logits[len(CONTENT) :])
    top = max(content, decoration)
    p_content = math.exp(content - top) / (
        math.exp(content - top) + math.exp(decoration - top)
    )
    prompts = CONTENT + DECORATION
    closest = max(range(len(prompts)), key=lambda i: logits[i])
    return {
        "label": "content" if p_content >= 0.5 else "decoration",
        "probabilities": {"content": p_content, "decoration": 1.0 - p_content},
        "kind_hint": prompts[closest][1],
        "model": MODEL,
    }


class ClipClassifier:
    name = "clip"

    def __init__(self, hub_cache: Path, need_mib: int, device: str = "cuda"):
        self.path = CLIP.snapshot(hub_cache)
        self.need_mib = need_mib
        self.device = device
        self._model: Any = None
        self._processor: Any = None
        self._text: Any = None

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _load(self) -> None:
        import torch
        from transformers import CLIPModel, CLIPProcessor

        model = CLIPModel.from_pretrained(self.path, dtype=torch.float16).to(self.device).eval()
        processor = CLIPProcessor.from_pretrained(self.path)
        prompts = [prompt for prompt, _ in CONTENT + DECORATION]
        with torch.inference_mode():
            tokens = processor(text=prompts, return_tensors="pt", padding=True).to(self.device)
            # Transformers 5 returns the projected embedding as pooler_output of an output
            # object, where version 4 returned the tensor itself.
            text = model.get_text_features(**tokens).pooler_output
            text = text / text.norm(dim=-1, keepdim=True)
        self._model, self._processor, self._text = model, processor, text

    def _unload(self) -> None:
        import gc

        import torch

        self._model = self._processor = self._text = None
        # A reference cycle in the model can keep its tensors alive past the line above;
        # collect it first, or empty_cache leaves that memory on the card.
        gc.collect()
        torch.cuda.empty_cache()

    async def load(self) -> None:
        await asyncio.to_thread(self._load)

    async def unload(self) -> None:
        await asyncio.to_thread(self._unload)

    def _logits(self, image: Image.Image) -> list[float]:
        import torch

        with torch.inference_mode():
            pixels = self._processor(images=image, return_tensors="pt").to(self.device)
            emb = self._model.get_image_features(
                pixel_values=pixels["pixel_values"].half()
            ).pooler_output
            emb = emb / emb.norm(dim=-1, keepdim=True)
            scale = self._model.logit_scale.exp()
            return (scale * emb @ self._text.T)[0].float().tolist()

    async def classify(self, image: Image.Image) -> dict[str, Any]:
        return decide(await asyncio.to_thread(self._logits, image))
