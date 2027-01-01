"""The routing file: an operator's own decision about which handler takes which file.

    [[pin]]
    path = "mappings/*.xlsx"     # relative to the ingest folder; `*` also matches `/`
    handler = "mapping"

    [[pin]]
    sha256 = "<64 hex digits>"   # follows the content, whatever the file is called
    handler = "document"

It sits at the root of the ingest folder, or the job names one, which then replaces it.
"""
from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from hive.ingest.names import shown

ROUTING_FILE = "hive-ingest-routing.toml"


class RoutingError(ValueError):
    """The routing file cannot be applied as written. Guessing would defeat the point of it."""


@dataclass(frozen=True)
class Pin:
    handler: str
    path: str | None = None
    sha256: str | None = None

    def matches(self, relative: str, digest: str | None) -> bool:
        if self.path is not None:
            return fnmatchcase(relative, self.path)
        return digest is not None and digest == self.sha256

    def record(self) -> dict[str, str]:
        key, value = ("path", self.path) if self.path is not None else ("sha256", self.sha256)
        return {key: str(value), "handler": self.handler}


def load_routing(source: Path, handlers: Sequence[str]) -> tuple[Pin, ...]:
    try:
        document = tomllib.loads(source.read_text(encoding="utf-8-sig"))
    except OSError as error:
        raise RoutingError(f"routing file {source} cannot be read: {error}") from error
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise RoutingError(f"routing file {source} is not valid TOML: {error}") from error
    unknown = sorted(set(document) - {"pin"})
    if unknown or not isinstance(document.get("pin", []), list):
        raise RoutingError(
            f"routing file {source} may hold only [[pin]] tables, found: {', '.join(unknown)}")
    return tuple(_pin(source, number, table, handlers)
                 for number, table in enumerate(document.get("pin", []), 1))


def _pin(source: Path, number: int, table: object, handlers: Sequence[str]) -> Pin:
    where = f"routing file {source}, pin {number}"
    if not isinstance(table, dict):
        raise RoutingError(f"{where} is not a table")
    unknown = sorted(set(table) - {"path", "sha256", "handler"})
    if unknown:
        raise RoutingError(f"{where} has unknown keys: {', '.join(unknown)}")
    handler = table.get("handler")
    if not isinstance(handler, str) or handler not in handlers:
        raise RoutingError(
            f"{where} needs a handler from: {', '.join(handlers)}. It names {handler!r}.")
    if ("path" in table) == ("sha256" in table):
        raise RoutingError(f"{where} needs exactly one of path or sha256")
    if "path" in table:
        pattern = table["path"]
        if not isinstance(pattern, str) or not pattern.strip():
            raise RoutingError(f"{where} has an empty path pattern")
        return Pin(handler, path=pattern)
    digest = str(table["sha256"]).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise RoutingError(f"{where}: sha256 must be 64 hex digits")
    return Pin(handler, sha256=digest)


def matching_pin(
    pins: Sequence[Pin], relative: str, digest: str | None
) -> tuple[Pin | None, list[Pin]]:
    """(the pin that settles this file, every pin that matched it)."""
    matched = [p for p in pins if p.matches(relative, digest)]
    if not matched:
        return None, matched
    if len({p.handler for p in matched}) > 1:
        raise RoutingError(
            f"{shown(relative)}: pins disagree: " + "; ".join(str(p.record()) for p in matched))
    by_content = [p for p in matched if p.sha256 is not None]
    return (by_content or matched)[0], matched
