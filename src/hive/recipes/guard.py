"""What a recipe folder may never hold, and what a typed value must not look like to be kept."""
from __future__ import annotations

import re
from typing import Any

from hive.recipes import RecipeError

# The bearer characters leave out `{`, `<` and `$`: `Bearer {{variable}}` or `Bearer <token>` is how a
# document names a token it does not hold.
_STORED = (
    ("a JSON web token", re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.")),
    ("a bearer token", re.compile(r"\bbearer\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE)),
    ("a private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("a login inside an address", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s/@:{}]+:[^\s/@{}]+@", re.IGNORECASE)),
)
_SECRET_NAME = re.compile(r"password|passwd|secret|token|api[_-]?key", re.IGNORECASE)


def refuse_secrets(node: Any, where: str, path: str = "") -> None:
    """Refuse a folder that stores a secret, naming the file and the key, never the value."""
    if isinstance(node, dict):
        for key, value in node.items():
            refuse_secrets(value, where, f"{path}.{key}" if path else str(key))
    elif isinstance(node, list):
        for position, value in enumerate(node):
            refuse_secrets(value, where, f"{path}[{position}]")
    elif isinstance(node, str):
        for what, pattern in _STORED:
            if pattern.search(node):
                raise RecipeError(f"{where}: {path} stores {what}. A recipe folder holds no secrets.")


def names_secret(key: str) -> bool:
    return _SECRET_NAME.search(key) is not None
