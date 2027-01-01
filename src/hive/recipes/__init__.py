"""Request recipes: data that says which API requests make one kind of test data.

The package reads a recipe folder and assembles request text from it. It opens no socket and
sends nothing: a person pastes the text into their own API client.
"""
from __future__ import annotations

from collections.abc import Mapping


class RecipeError(Exception):
    """A recipe folder, or a value given to a recipe, that cannot be used."""


def only_keys(entry: Mapping, known: set[str], where: str) -> None:
    """A misspelt key is refused: read as absent, it would drop the safeguard it names."""
    if unknown := set(map(str, entry)) - known:
        raise RecipeError(f"{where}: unknown keys: {', '.join(sorted(unknown))}")


def only_lists(entry: Mapping, keys: tuple[str, ...], where: str) -> None:
    """A bare text where a list belongs would be matched letter by letter."""
    for key in keys:
        if key in entry and not isinstance(entry[key], list):
            raise RecipeError(f"{where}: {key} is a list")
