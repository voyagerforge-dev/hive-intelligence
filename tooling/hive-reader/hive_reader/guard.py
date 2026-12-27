"""The repetition guard: stop a VLM answer that has started repeating itself.

On some pictures PaddleOCR-VL falls into a loop and writes the same cell or line until
max_tokens, which measured at 70-75 s per picture against 1.5-5 s for a normal answer.
"""

from __future__ import annotations

# The guard trips when the last WINDOW characters are one block of at most MAX_PERIOD
# characters written over and over. A real table reaches that only with about 60 identical
# rows of a five-column table, or 340 empty cells in a row.
WINDOW = 2048
MAX_PERIOD = 256


def repeating(text: str, window: int = WINDOW, max_period: int = MAX_PERIOD) -> bool:
    if len(text) < window:
        return False
    tail = text[-window:]
    return any(tail[period:] == tail[:-period] for period in range(1, max_period + 1))
