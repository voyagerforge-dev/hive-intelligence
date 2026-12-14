"""PaddleOCR-VL's `Spotting:` answer as text spans with four-corner polygons.

The answer writes each text run followed by its four corners as eight location tokens,
`<|LOC_x1|><|LOC_y1|>...<|LOC_x4|><|LOC_y4|>`, each on a 0-1000 scale of the picture.
"""

from __future__ import annotations

import re
from typing import Any

_LOC = re.compile(r"<\|LOC_(\d+)\|>")
_RUN = re.compile(r"((?:\s*<\|LOC_\d+\|>){8})")


def parse(answer: str) -> list[dict[str, Any]]:
    spans: list[dict[str, Any]] = []
    text = ""
    for part in _RUN.split(answer):
        values = [int(v) for v in _LOC.findall(part)]
        if len(values) == 8 and _RUN.fullmatch(part):
            if text.strip():
                spans.append({
                    "text": text.strip(),
                    "polygon": [[min(values[i], 1000), min(values[i + 1], 1000)]
                                for i in range(0, 8, 2)],
                })
            text = ""
        else:
            text += _LOC.sub("", part)
    return spans
