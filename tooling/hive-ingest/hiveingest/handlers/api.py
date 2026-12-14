"""API specifications. A claimed file goes to hive-apispec, which writes the records."""
from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from hiveapispec.run import build

from hiveingest.handlers.base import FormatHandler

# detected format -> the format hive-apispec reads it as. The content proved each of them.
PROVEN = {
    "openapi": "openapi", "json-schema": "json-schema", "postman-collection": "postman",
    # holds no request: its record lists its variables
    "postman-environment": "postman-environment",
    "xsd": "xsd", "wsdl": "wsdl",
}


class ApiHandler(FormatHandler):
    name = "api"
    certain = frozenset(PROVEN)
    _pinnable = frozenset(PROVEN) | frozenset({"json", "text", "xml"})

    def supports_pin(self, fmt: str) -> bool:
        return fmt in self._pinnable

    def extract(self, root: Path, entries: Sequence[Mapping[str, object]],
                out: str | os.PathLike[str], product: str, *, id_prefix: str | None = None,
                plugin: str | os.PathLike[str] | None = None) -> dict[str, object]:
        """Records of these ledger entries, built and checked by hive-apispec.

        A file that a pin gave to this handler, and whose format is not a proven one, is read
        by its own content: a fragment that a specification refers to is such a file.
        """
        files = [(str(e["path"]), PROVEN.get(str(e["format"]))) for e in entries]
        # fspath, not Path: an empty string must reach build's refusal and not become ".".
        return build(root, os.fspath(out), product, id_prefix=id_prefix,
                     plugin_path=None if plugin is None else os.fspath(plugin),
                     files=files).summary()
