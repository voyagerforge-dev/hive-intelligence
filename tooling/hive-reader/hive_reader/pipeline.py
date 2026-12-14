"""The picture readers: layout first, then PaddleOCR-VL on what the layout found."""

from __future__ import annotations

import logging
import time
from typing import Any

from PIL import Image

from . import otsl, spotting
from .gpu import Arbiter
from .models import LAYOUT, PADDLEOCR_VL
from .vlm import MAX_PIXELS

log = logging.getLogger("hive_reader.pipeline")

MODEL = f"{PADDLEOCR_VL.version} layout={LAYOUT.version}"
TABLE_PROMPT = "Table Recognition:"
TABLE_MAX_TOKENS = 4096
# The model's own default picture size, at which the table measurements were taken.
TABLE_MAX_PIXELS = 1280 * 28 * 28
SPOTTING_PROMPT = "Spotting:"
# A dense screenshot measured at up to 2,376 location tokens, eight per text run.
SPOTTING_MAX_TOKENS = 8192
# The model card's Spotting preparation: pictures under 1500 px on both sides are read at
# twice their size, and up to 2048 visual patches of 28 x 28 px instead of 1280.
SPOTTING_UPSCALE_BELOW = 1500
SPOTTING_MAX_PIXELS = MAX_PIXELS
# A layout box smaller than this on either side is not cropped and read.
MIN_TABLE_SIDE = 8

# Any answer cut short outranks stop; a reason vLLM adds later outranks both.
_FINISH_RANK = {"stop": 0, "length": 1, "repetition": 2}


def worst(reasons: list[str]) -> str:
    """The finish reason a caller has to act on, across every VLM answer of a request."""
    return max(reasons, key=lambda r: _FINISH_RANK.get(r, len(_FINISH_RANK)), default="stop")


class Reader:
    def __init__(self, arbiter: Arbiter, layout: Any, vlm: Any):
        self.arbiter = arbiter
        self.layout = layout
        self.vlm = vlm

    async def regions(self, image: Image.Image) -> list[dict[str, Any]]:
        started = time.monotonic()
        async with self.arbiter.use("layout"):
            regions = await self.layout.detect(image)
        log.info("layout pass: %d regions in %.0f ms", len(regions),
                 (time.monotonic() - started) * 1000)
        return regions

    async def tables(
        self, image: Image.Image, regions: list[dict[str, Any]]
    ) -> tuple[list[dict[str, Any]], list[str]]:
        boxes = [
            r["box"] for r in regions
            if r["label"] == "table"
            and r["box"][2] - r["box"][0] >= MIN_TABLE_SIDE
            and r["box"][3] - r["box"][1] >= MIN_TABLE_SIDE
        ]
        if not boxes:
            return [], []
        tables: list[dict[str, Any]] = []
        finishes: list[str] = []
        async with self.arbiter.use("paddleocr_vl"):
            for box in boxes:
                # The crop goes in unmasked: PaddleOCR's own pipeline replaces small icons
                # inside cells with image placeholders, which lost every check and cross mark
                # (0/72) that this direct read keeps (72/72).
                text, finish = await self.vlm.read(image.crop(tuple(box)), TABLE_PROMPT,
                                                   TABLE_MAX_TOKENS, TABLE_MAX_PIXELS)
                finishes.append(finish)
                table = otsl.parse(text)
                if table is not None:
                    tables.append(table)
        return tables, finishes

    async def spans(self, image: Image.Image) -> tuple[list[dict[str, Any]], str]:
        size = image.size
        if max(size) < SPOTTING_UPSCALE_BELOW:
            image = image.resize((size[0] * 2, size[1] * 2), Image.Resampling.LANCZOS)
        async with self.arbiter.use("paddleocr_vl"):
            text, finish = await self.vlm.read(image, SPOTTING_PROMPT, SPOTTING_MAX_TOKENS,
                                               SPOTTING_MAX_PIXELS)
        return spotting.parse(text), finish

    async def table(self, image: Image.Image) -> dict[str, Any]:
        regions = await self.regions(image)
        tables, finishes = await self.tables(image, regions)
        return {"tables": tables, "layout_regions": regions, "finish_reason": worst(finishes),
                "model": MODEL}

    async def positions(self, image: Image.Image) -> dict[str, Any]:
        regions = await self.regions(image)
        spans, finish = await self.spans(image)
        return {"layout_regions": regions, "spans": spans, "finish_reason": finish,
                "model": MODEL}

    async def read(self, image: Image.Image) -> dict[str, Any]:
        regions = await self.regions(image)
        tables, finishes = await self.tables(image, regions)
        spans, finish = await self.spans(image)
        return {"tables": tables, "spans": spans, "layout_regions": regions,
                "finish_reason": worst([*finishes, finish]), "model": MODEL}
