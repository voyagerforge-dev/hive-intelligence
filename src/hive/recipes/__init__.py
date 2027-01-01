"""Request recipes: data that says which API requests make one kind of test data.

The package reads a recipe folder and assembles request text from it. It opens no socket and
sends nothing: a person pastes the text into their own API client.
"""
from __future__ import annotations


class RecipeError(Exception):
    """A recipe folder, or a value given to a recipe, that cannot be used."""
