"""The version family of a file, from its name stem.

One document often arrives as many files (`Design.V.1.3.docx`, `Design v1.4 - Copy.docx`).
Their names differ only in a trailing version, date, copy mark or status word. What is left
after those are taken off the end of the stem is the family.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

_SEPARATOR = r"[ _.\-]+"
# Each pattern takes one token, and the separators before it, off the end of a stem. A bare
# integer is never a version: `Rollout Wave 2` is its own document.
_VERSION = re.compile(
    rf"{_SEPARATOR}\(?v(?:er(?:sion)?)?[ _.\-]*(\d+(?:[._]\d+)*)\)?$", re.IGNORECASE)
_DOTTED = re.compile(r"[ _\-]+(\d{1,3}\.\d{1,3}(?:\.\d{1,3})?)$")
_OTHER = (
    re.compile(r"[ _.\-]*\(\d{1,3}\)$"),
    re.compile(rf"{_SEPARATOR}(?:copy|final|draft|updated|signed)$", re.IGNORECASE),
    re.compile(rf"{_SEPARATOR}(?:19|20)\d{{2}}[-_.]?(?:0[1-9]|1[0-2])[-_.]?"
               r"(?:0[1-9]|[12]\d|3[01])(?:[-_]\d{4,6})?$"),
    re.compile(rf"{_SEPARATOR}\d{{1,2}}[-_.]\d{{1,2}}[-_.](?:19|20)?\d{{2}}$"),
)


def version_family(name: str) -> tuple[str, str | None]:
    """(family key, version named in the file name or None)."""
    stem = PurePosixPath(name).stem.rstrip(" _.-")
    version: str | None = None
    # `.docx` was taken off above; a stem such as `Design.V.1` has since lost nothing else.
    while True:
        for pattern, is_version in ((_VERSION, True), *((p, False) for p in _OTHER),
                                    (_DOTTED, True)):
            match = pattern.search(stem)
            if match and stem[: match.start()].strip(" _.-"):
                if is_version and version is None:
                    version = match.group(1).replace("_", ".")
                stem = stem[: match.start()].rstrip(" _.-")
                break
        else:
            break
    family = re.sub(_SEPARATOR, " ", stem).strip().casefold()
    return family or PurePosixPath(name).name.casefold(), version
