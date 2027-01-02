"""The expressions a recipe folder may use: Jinja's expression syntax in its sandbox.

A folder states rules and computed values as data. It never ships code, so loading one cannot
run anything on the server.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any

from jinja2 import ChainableUndefined, TemplateError
from jinja2.sandbox import ImmutableSandboxedEnvironment

from hive.recipes import RecipeError


class ExpressionError(RecipeError):
    """A Jinja expression or text template failed while evaluating."""


class _Environment(ImmutableSandboxedEnvironment):
    def getattr(self, obj: Any, attribute: str) -> Any:
        # A key named like a dict method (`items`, `values`) is the key, not the method.
        if isinstance(obj, dict) and attribute in obj:
            return obj[attribute]
        return super().getattr(obj, attribute)

    def getitem(self, obj: Any, argument: Any) -> Any:
        # Jinja would answer a missing `data['items']` with the dict's method.
        if isinstance(obj, dict) and argument not in obj:
            return self.undefined(obj=obj, name=argument)
        return super().getitem(obj, argument)


_ENV = _Environment(undefined=ChainableUndefined)


def _shifted(value: object, minutes: int) -> dict[str, str] | None:
    """The date and time of an ISO instant in a zone `minutes` from UTC. One without a zone is UTC."""
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if moment.tzinfo:
        moment = moment.astimezone(UTC)
    moment += timedelta(minutes=minutes)
    return {"date": moment.strftime("%Y-%m-%d"), "time": moment.strftime("%H:%M")}


# What an expression or a text can raise from the folder's own data.
_FAILURES = (TemplateError, TypeError, ValueError, KeyError, ZeroDivisionError, OverflowError, re.error)


_ENV.filters["shifted"] = _shifted
_ENV.filters["before"] = lambda value, separator: str(value).split(separator, 1)[0]
_ENV.tests["matching"] = lambda value, pattern: (
    isinstance(value, str) and re.search(pattern, value) is not None)


@lru_cache(maxsize=2048)
def _expression(source: str):
    return _ENV.compile_expression(source)


@lru_cache(maxsize=2048)
def _template(source: str):
    return _ENV.from_string(source)


def evaluate(source: str, context: Mapping[str, Any]) -> Any:
    try:
        return _expression(source)(**context)
    except _FAILURES as error:
        raise ExpressionError(f"the expression {source!r} failed: {error}") from None


def fill(source: str, context: Mapping[str, Any]) -> str:
    try:
        return _template(source).render(context).strip()
    except _FAILURES as error:
        raise ExpressionError(f"the text {source!r} failed: {error}") from None


def check_syntax(source: str, *, text: bool = False) -> None:
    try:
        (_template if text else _expression)(source)
    except TemplateError as error:
        raise RecipeError(f"{source!r} is not a valid {'text' if text else 'expression'}: {error}") from None
