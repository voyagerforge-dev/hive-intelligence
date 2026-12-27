"""PP-DocLayoutV3: where a picture's tables, text, charts and images are, in reading order."""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from typing import Any

from PIL import Image

from .models import LAYOUT

MODEL = LAYOUT.version


class LayoutDetector:
    name = "layout"

    def __init__(self, hub_cache: Path, need_mib: int, device: str = "cuda"):
        self.path = LAYOUT.snapshot(hub_cache)
        self.need_mib = need_mib
        self.device = device
        self._model: Any = None
        self._processor: Any = None

    @property
    def loaded(self) -> bool:
        return self._model is not None

    def _load(self) -> None:
        from transformers import AutoImageProcessor, AutoModelForObjectDetection

        model = AutoModelForObjectDetection.from_pretrained(self.path).to(self.device).eval()
        self._processor = AutoImageProcessor.from_pretrained(self.path)
        self._model = model

    def _unload(self) -> None:
        import gc

        import torch

        self._model = self._processor = None
        # A reference cycle in the model can keep its tensors alive past the line above;
        # collect it first, or empty_cache leaves that memory on the card.
        gc.collect()
        torch.cuda.empty_cache()

    async def load(self) -> None:
        await asyncio.to_thread(self._load)

    async def unload(self) -> None:
        await asyncio.to_thread(self._unload)

    def _detect(self, image: Image.Image) -> list[dict[str, Any]]:
        import torch

        with torch.inference_mode():
            inputs = self._processor(images=image, return_tensors="pt").to(self.device)
            outputs = self._model(**inputs)
            result = self._processor.post_process_object_detection(
                outputs, target_sizes=[image.size[::-1]]
            )[0]
        labels = self._model.config.id2label
        regions = []
        detections = zip(result["scores"], result["labels"], result["boxes"], strict=True)
        for score, label, box in detections:
            x1, y1, x2, y2 = box.tolist()
            regions.append(
                {
                    "label": labels[int(label)],
                    "score": round(float(score), 4),
                    "box": [
                        max(0, math.floor(x1)),
                        max(0, math.floor(y1)),
                        min(image.width, math.ceil(x2)),
                        min(image.height, math.ceil(y2)),
                    ],
                }
            )
        return regions

    async def detect(self, image: Image.Image) -> list[dict[str, Any]]:
        """Regions in the model's reading order, boxes in the picture's pixels."""
        return await asyncio.to_thread(self._detect, image)
