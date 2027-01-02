"""The requests of one recipe variant for a set of field values. Pure: they depend on the arguments alone."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from hive.recipes import RecipeError
from hive.recipes.expr import evaluate
from hive.recipes.template import OMIT, coerce, derive, is_empty, render, set_path

# Names an expression or a template reads that no field or derived value may take.
RESERVED = ("env", "lookup", "settings", "requests", "body", "step", "rows", "row_number", "default")


@dataclass(frozen=True)
class Request:
    step: Mapping[str, Any]
    body: Any
    query: Mapping[str, Any] | None
    scope: Mapping[str, Any]
    """The values the body was rendered from, with the row of a repeated step."""


def applies(entry: Mapping[str, Any], variant: str) -> bool:
    """Whether a field, step or attribute with `only` / `except` is part of the variant."""
    return ((not entry.get("only") or variant in entry["only"])
            and variant not in (entry.get("except") or ()))


def variant_of(recipe: Mapping[str, Any], variant: str) -> Mapping[str, Any]:
    for entry in recipe["variants"]:
        if entry["id"] == variant:
            return entry
    known = ", ".join(entry["id"] for entry in recipe["variants"])
    raise RecipeError(f"recipe {recipe['id']} has no variant {variant!r}. Its variants are {known}")


def fields_of(recipe: Mapping[str, Any], variant: str) -> list[Mapping[str, Any]]:
    return [field for field in recipe["form"] if applies(field, variant)]


def static_default(field: Mapping[str, Any], variant: str) -> Any:
    default_for = field.get("default_for") or {}
    return default_for[variant] if variant in default_for else field.get("default")


def _coerce(kind: str, value: Any, *, present: bool) -> Any:
    if kind == "boolean" and present and is_empty(value):
        return None
    return coerce(kind, value)


def coerce_field(field: Mapping[str, Any], value: Any, *, present: bool = True) -> Any:
    if field["kind"] != "table":
        return _coerce(field["kind"], value, present=present)
    rows = []
    for position, row in enumerate(value or []):
        if not isinstance(row, Mapping):
            raise RecipeError(f"{field['id']}: each row is a mapping of column to value")
        if unknown := set(row) - {column["id"] for column in field["columns"]}:
            raise RecipeError(f"{field['id']}: no such column: {', '.join(sorted(map(str, unknown)))}")
        cells = {column["id"]: _coerce(column["kind"], row.get(column["id"], column.get("default")),
                                       present=column["id"] in row)
                 for column in field["columns"]}
        rows.append(dict(cells, row_number=position + 1))
    return rows


def form_context(recipe: Mapping[str, Any], variant: str, values: Mapping[str, Any],
                 extra: Mapping[str, Any]) -> dict[str, Any]:
    """The field defaults, then `values`, then what the variant fixes, without derived expressions."""
    fixed = variant_of(recipe, variant).get("values") or {}
    out: dict[str, Any] = dict(extra)
    for field in recipe["form"]:
        name = field["id"]
        out[name] = (coerce_field(field, values.get(name, static_default(field, variant)),
                                  present=name in values)
                     if applies(field, variant) else None)
    out.update(fixed)
    return out


def context(recipe: Mapping[str, Any], variant: str, values: Mapping[str, Any],
            extra: Mapping[str, Any]) -> dict[str, Any]:
    """The field defaults, then `values`, then what the variant fixes, then the derived values."""
    out = form_context(recipe, variant, values, extra)
    for name, rule in (recipe.get("derived") or {}).items():
        out[name] = derive(name, rule, out)
    return out


def steps_of(recipe: Mapping[str, Any], variant: str,
             enabled: Mapping[str, bool] | None = None) -> list[Mapping[str, Any]]:
    out = []
    for step in recipe["steps"]:
        if not applies(step, variant):
            continue
        optional = step.get("optional")
        on = optional.get("default", True) if optional else True
        if optional and enabled and step["id"] in enabled:
            on = bool(enabled[step["id"]])
        if on:
            out.append(step)
    return out


def _set(value: Any) -> bool:
    return value is not None and value != "" and value is not False


def body_of(step: Mapping[str, Any], scope: Mapping[str, Any], variant: str) -> Any:
    template = step.get("body")
    if template is None:
        return None
    body = render(template, scope)
    if body is OMIT:
        body = [] if isinstance(template, list) else {}
    targets = set()
    for attribute in step.get("attributes") or []:
        target = attribute["target"]
        targets.add(target.rsplit(".", 1)[-1].split("[")[0])
        if not applies(attribute, variant):
            continue
        if attribute.get("when") and not _set(scope.get(attribute["when"])):
            continue
        value = attribute["value"]
        if isinstance(value, str):
            value = render(value, scope)
        if value is not OMIT:
            set_path(body, target, attribute["name"], value)
    # A template writes an empty object to place its attributes; one that got none is not sent.
    _drop_empty(body, targets)
    return body


def _drop_empty(node: Any, keys: set[str]) -> None:
    if isinstance(node, dict):
        for key in keys & node.keys():
            if node[key] == {}:
                del node[key]
        for value in node.values():
            _drop_empty(value, keys)
    elif isinstance(node, list):
        for value in node:
            _drop_empty(value, keys)


def query_of(step: Mapping[str, Any], scope: Mapping[str, Any]) -> dict[str, Any] | None:
    out = {}
    for name, template in (step.get("query") or {}).items():
        value = render(template, scope)
        if value is not OMIT and value is not None and value != "":
            out[name] = value
    return out or None


def requests(recipe: Mapping[str, Any], variant: str, values: Mapping[str, Any],
             enabled: Mapping[str, bool] | None = None,
             extra: Mapping[str, Any] | None = None) -> tuple[dict[str, Any], list[Request]]:
    """(context, requests) of the steps that are on. A step with `each: <table>` gives one request
    per row, and `when` leaves a step (or a row of it) out."""
    ctx = context(recipe, variant, values, extra or {})
    out = []
    for step in steps_of(recipe, variant, enabled):
        table = step.get("each")
        rows = (ctx.get(table) or []) if table else [None]
        for row in rows:
            scope = dict(ctx)
            if table:
                scope[step.get("as", "row")] = row
            for name, rule in (step.get("derived") or {}).items():
                scope[name] = derive(name, rule, scope)
            if step.get("when") and not evaluate(step["when"], scope):
                continue
            out.append(Request(step, body_of(step, scope, variant), query_of(step, scope), scope))
    return ctx, out
