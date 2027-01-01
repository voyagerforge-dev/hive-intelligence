"""The old import names of what is now under `hive`.

The last release of each old distribution installs one small package under the old name, which
calls `alias`. Old imports and `python -m` then reach the one copy of the code, so that a module
imported under both names is one module with one state.
"""
from __future__ import annotations

import importlib
import importlib.abc
import importlib.util
import sys
import warnings
from importlib.machinery import ModuleSpec
from types import CodeType, ModuleType
from typing import cast


class _Renamed(importlib.abc.MetaPathFinder, importlib.abc.Loader):
    def __init__(self, old: str, new: str) -> None:
        self.old, self.new = old, new
        self._specs: dict[str, ModuleSpec | None] = {}

    def _renamed(self, name: str) -> str:
        return self.new + name[len(self.old):]

    def find_spec(self, name: str, path: object = None, target: object = None) -> ModuleSpec | None:
        if not name.startswith(f"{self.old}."):
            return None
        found = importlib.util.find_spec(self._renamed(name))
        if found is None:
            return None
        # `python -m` sets `__file__` from the origin.
        return importlib.util.spec_from_loader(
            name, self, origin=found.origin,
            is_package=found.submodule_search_locations is not None)

    def create_module(self, spec: ModuleSpec) -> ModuleType:
        module = importlib.import_module(self._renamed(spec.name))
        self._specs[module.__name__] = module.__spec__
        return module

    def exec_module(self, module: ModuleType) -> None:
        # The import system gives the module the alias's spec after `create_module`. Its own is
        # put back: `importlib.resources` and `reload` work from it.
        module.__spec__ = self._specs.pop(module.__name__)

    def get_code(self, name: str) -> CodeType | None:
        """The code `python -m <old name>` runs."""
        found = importlib.util.find_spec(self._renamed(name))
        assert found is not None and found.loader is not None
        return cast("CodeType | None", found.loader.get_code(found.name))  # type: ignore[attr-defined]


def alias(old: str, new: str) -> None:
    """Make `old` and everything under it name the modules under `new`."""
    warnings.warn(f"{old} is now {new}, in the vf-hive distribution.", DeprecationWarning,
                  stacklevel=3)
    sys.meta_path.insert(0, _Renamed(old, new))
    sys.modules[old] = importlib.import_module(new)
