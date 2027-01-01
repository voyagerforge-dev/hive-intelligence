"""How a body template of a recipe becomes a request body.

* `${name}` inside text is replaced by the value; `${row.id}` reads a field of a row.
* Text that is exactly `${name}` takes the typed value. An empty value leaves the key out,
  and a mapping or list that becomes empty that way is left out too.
* `{$each: list, $as: alias, $index: counter, $with: {alias: list}, $item: template}` repeats the
  template for each value or row.
* `{$if: expression, $then: template, $else: template}` chooses one.
* `{{name}}` is never touched: it is a variable of the API client.
"""
from __future__ import annotations

import math
import re
from collections.abc import Iterator, Mapping
from typing import Any

from hive.recipes import RecipeError
from hive.recipes.expr import evaluate

REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_.]*)\}")
FULL = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_.]*)\}$")
EACH_KEYS = {"$each", "$as", "$index", "$with", "$item"}
IF_KEYS = {"$if", "$then", "$else"}
OMIT = object()


def is_empty(value: object) -> bool:
    return value is None or value == ""


def as_text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def lookup(context: Mapping[str, Any], name: str) -> Any:
    first, *rest = name.split(".")
    if first not in context:
        raise RecipeError(f"unknown value ${{{name}}}")
    value = context[first]
    for part in rest:
        if value is None:
            return None
        if not isinstance(value, Mapping) or part not in value:
            raise RecipeError(f"unknown value ${{{name}}}")
        value = value[part]
    return value


def render(node: Any, context: Mapping[str, Any]) -> Any:
    if isinstance(node, str):
        if whole := FULL.match(node):
            value = lookup(context, whole[1])
            return OMIT if is_empty(value) else value
        return REF.sub(lambda found: as_text(lookup(context, found[1])), node)
    if isinstance(node, dict):
        if "$if" in node:
            if set(node) - IF_KEYS or "$then" not in node:
                raise RecipeError("a choice has the keys $if, $then and maybe $else")
            chosen = "$then" if evaluate(node["$if"], context) else "$else"
            return render(node[chosen], context) if chosen in node else OMIT
        out = {key: rendered for key, value in node.items()
               if (rendered := render(value, context)) is not OMIT}
        return out if out or not node else OMIT
    if isinstance(node, list):
        items: list[Any] = []
        for value in node:
            if isinstance(value, dict) and "$each" in value:
                items.extend(_repeat(value, context))
            elif (rendered := render(value, context)) is not OMIT:
                items.append(rendered)
        return items if items or not node else OMIT
    return node


def _repeat(node: dict, context: Mapping[str, Any]) -> Iterator[Any]:
    if set(node) - EACH_KEYS or not {"$each", "$as", "$item"} <= set(node):
        raise RecipeError("a repeat has the keys $each, $as, $item and maybe $index and $with")
    values = lookup(context, node["$each"])
    parallel = {alias: lookup(context, name) or [] for alias, name in (node.get("$with") or {}).items()}
    if is_empty(values):
        return
    if not isinstance(values, list):
        raise RecipeError(f"$each {node['$each']}: the value is not a list")
    for position, value in enumerate(values):
        inner = dict(context)
        inner[node["$as"]] = value
        if counter := node.get("$index"):
            inner[counter] = str(position + 1)
        for alias, others in parallel.items():
            inner[alias] = others[position] if position < len(others) else None
        if (rendered := render(node["$item"], inner)) is not OMIT:
            yield rendered


def refs(node: Any, path: str = "") -> Iterator[tuple[str, str]]:
    """(value name, body path) for every `${...}` of a template."""
    if isinstance(node, str):
        for name in REF.findall(node):
            yield name, path
    elif isinstance(node, dict) and "$each" in node:
        yield node["$each"], path
        own = {node.get("$as"), node.get("$index"), *(node.get("$with") or {})}
        for name in (node.get("$with") or {}).values():
            yield name, path
        for name, inner in refs(node.get("$item"), path):
            if name.split(".")[0] not in own:
                yield name, inner
    elif isinstance(node, dict) and "$if" in node:
        yield from refs(node.get("$then"), path)
        yield from refs(node.get("$else"), path)
    elif isinstance(node, dict):
        for key, value in node.items():
            yield from refs(value, f"{path}.{key}" if path else key)
    elif isinstance(node, list):
        for position, value in enumerate(node):
            yield from refs(value, f"{path}[{position}]")


def coerce(kind: str, value: Any) -> Any:
    if kind == "list":
        if value in (None, "", []):
            return None
        if not isinstance(value, (str, list)):
            raise RecipeError(f"{value!r} is not a list")
        parts = re.split(r"[\n,]", value) if isinstance(value, str) else value
        return [str(part).strip() for part in parts if str(part).strip()] or None
    if kind == "boolean":
        if isinstance(value, str):
            return value.lower() in ("true", "yes", "1", "on")
        return bool(value)
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        raise RecipeError(f"{value!r} is not one {kind} value")
    if kind == "number":
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            raise RecipeError(f"{value!r} is not a number") from None
        # A boolean would pass as 0 or 1, and a body cannot hold NaN or Infinity.
        if isinstance(value, bool) or not math.isfinite(number):
            raise RecipeError(f"{value!r} is not a number")
        return int(number) if number.is_integer() else number
    return value if isinstance(value, str) else str(value)


def derive(name: str, rule: Any, context: Mapping[str, Any]) -> Any:
    """A derived value: a template, `{count: list}`, `{first: [names]}`, `{text: name}` or `{expr: ...}`."""
    if isinstance(rule, dict):
        if list(rule) == ["expr"]:
            return evaluate(rule["expr"], context)
        if list(rule) == ["count"]:
            values = lookup(context, rule["count"])
            return len(values) if isinstance(values, list) and values else None
        if list(rule) == ["first"]:
            return next((value for source in rule["first"]
                         if not is_empty(value := lookup(context, source))), None)
        if list(rule) == ["text"]:
            value = lookup(context, rule["text"])
            return None if is_empty(value) else as_text(value)
        raise RecipeError(f"derived {name}: expected a template, count, first, text or expr")
    rendered = render(rule, context)
    return None if rendered is OMIT else rendered


def leaf_paths(node: Any, prefix: str = "") -> Iterator[str]:
    """The path of every scalar or empty container of a body, with list indexes."""
    if isinstance(node, dict) and node:
        for key, value in node.items():
            yield from leaf_paths(value, f"{prefix}.{key}" if prefix else key)
    elif isinstance(node, list) and node:
        for position, value in enumerate(node):
            yield from leaf_paths(value, f"{prefix}[{position}]")
    else:
        yield prefix


_SEGMENT = re.compile(r"([^.\[\]]*)(?:\[(\d+|\*)\])?")


def set_path(body: Any, path: str, name: str, value: Any) -> None:
    """Set `body.<path>.<name>`. The path may hold `[0]`, or `[*]` for every item of a list."""
    nodes = [body]
    for segment in path.split(".") if path else []:
        found = _SEGMENT.fullmatch(segment)
        if not found or (not found[1] and found[2] is None):
            raise RecipeError(f"bad target path {path!r}")
        key, index = found[1], found[2]
        following: list[Any] = []
        for node in nodes:
            if key and index is None:
                following.append(node.setdefault(key, {}))
                continue
            items = node.get(key) if key else node
            if index == "*" and items is None:
                continue
            if not isinstance(items, list) or (index != "*" and int(index) >= len(items)):
                raise RecipeError(f"target {path!r}: the body has no such list item")
            following.extend(items if index == "*" else [items[int(index)]])
        nodes = following
    for node in nodes:
        node[name] = value
