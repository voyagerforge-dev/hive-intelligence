"""The seam for what belongs to one corpus and not to the engine.

A corpus keeps its vendor rules in a Python file of its own and names it with `--plugin`. The
file defines `plugin`, an instance of a `Plugin` subclass. The engine never looks for such a
file by itself, and never inside the folder of specifications: those files are data.
"""
from __future__ import annotations

import hashlib
import importlib.util
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hive.apispec.model import Operation, Parsed, SourceDocument, SpecError


@dataclass
class OperationExtra:
    """What a vendor rule adds to one operation record."""

    lines: list[str] = field(default_factory=list)  # Markdown, shown above the source
    gaps: list[str] = field(default_factory=list)
    request_body: str | None = None  # replaces the label, for example `guessed`
    related: list[str] = field(default_factory=list)  # record ids


@dataclass
class ExtraRecord:
    """A record of the corpus's own kind, for example a how-to page.

    `path` is its place below `db/`. The body must not start a line with `<!-- `.
    """

    path: str
    kind: str
    group: str
    title: str
    description: str
    body: str
    tags: list[str] = field(default_factory=list)
    related: list[str] = field(default_factory=list)


class Plugin:
    """Every setting and method has a neutral answer, so a plug-in defines only what it needs."""

    # Add to each schema record an example body that the engine generates, with placeholder
    # values that no specification states.
    example_bodies: bool = False

    def documents(self, source: Path) -> list[SourceDocument] | None:
        """The specifications of a layout that is not a folder of specification files.

        Return None to let the engine read the folder. Documents that share one set of
        schemas should hand over the same `components.schemas` object.
        """
        return None

    def operation(self, operation: Operation, parsed: Parsed) -> OperationExtra | None:
        return None

    def records(self, parsed: Parsed, ids: dict[Any, str]) -> list[ExtraRecord]:
        """Further records. `ids` maps (group, module name) to the module record id."""
        return []


def load_plugin(path: str | Path | None) -> Plugin:
    if path is None:
        return Plugin()
    if not str(path).strip():
        raise SpecError("--plugin is empty: name the plug-in file of the corpus")
    file = Path(path).expanduser().resolve()
    if not file.is_file():
        raise SpecError(f"--plugin {file} is not a file")
    name = f"hiveapispec_plugin_{hashlib.sha256(str(file).encode()).hexdigest()[:8]}"
    spec = importlib.util.spec_from_file_location(name, file)
    if spec is None or spec.loader is None:
        raise SpecError(f"--plugin {file} cannot be imported")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    found = getattr(module, "plugin", None)
    if not isinstance(found, Plugin):
        raise SpecError(f"--plugin {file} defines no `plugin` of type hive.apispec.plugins.Plugin")
    return found
