"""File names as text that can be printed and sent."""
from __future__ import annotations

import os


def shown(value: object) -> str:
    """A name or message as valid text, even when a file name's bytes are not UTF-8.

    The ledger keeps such a name exactly. Anything that leaves it is shown with the bytes
    escaped, because a JSON reply cannot carry them.
    """
    return os.fsencode(str(value)).decode("utf-8", "backslashreplace")
