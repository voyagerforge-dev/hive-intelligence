"""`environments.yaml`: the stacks and environments a request can be built for."""
from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from hive.recipes import RecipeError, only_keys, only_lists
from hive.recipes.guard import SECRET_HEADER, names_secret, refuse_written_secrets

VARIABLE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]*)\}\}")
CHANGE_WARNING = "This request changes production data."
READ_NOTE = "This search reads production data."


@dataclass(frozen=True)
class Environment:
    name: str
    stack: str
    environment: str
    production: bool
    values: tuple[dict, ...]
    samples: Mapping[str, Any] = field(default_factory=dict)
    data: Mapping[str, Any] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"{self.name} (production)" if self.production else self.name

    def resolved(self, typed: Mapping[str, str] | None = None) -> dict[str, str]:
        """Each variable that has a value, with the `{{x}}` inside it filled. A typed value takes the
        place of the environment's own, so that a variable built from it follows, and is never filled
        itself: what a person types must not be able to grow the result without bound. An empty one is
        left out, so that `{{token}}` stays a variable in the request."""
        own = {row["key"]: row["value"] for row in self.values if row["value"]}
        done = {key: str(value) for key, value in (typed or {}).items() if value}

        def fill(key: str, inside: frozenset[str]) -> str:
            if key in done:
                return done[key]
            if key not in own or key in inside:
                return "{{" + key + "}}"
            done[key] = VARIABLE.sub(lambda found: fill(found[1], inside | {key}), own[key])
            return done[key]

        for key in own:
            fill(key, frozenset())
        return done


@dataclass(frozen=True)
class Environments:
    default: str
    all: Mapping[str, Environment]
    base: str
    components: Mapping[str, str]
    """{first segment of a path: the variable that holds its address}"""
    names: frozenset[str]
    """The variables an environment can give."""
    warning: str
    note: str
    headers: tuple[tuple[str, str], ...]

    def get(self, name: str) -> Environment:
        if name not in self.all:
            raise RecipeError(f"no environment {name!r}. The environments are {', '.join(self.all)}")
        return self.all[name]


def parse_environments(doc: Any, where: str) -> Environments:
    if not isinstance(doc, dict) or not doc.get("stacks") or not doc.get("variables"):
        raise RecipeError(f"{where}: needs variables, stacks and default")
    only_keys(doc, {"default", "blank", "base", "warnings", "variables", "headers", "stacks"}, where)
    only_keys(doc.get("default") or {}, {"stack", "environment"}, f"{where}: default")
    only_keys(doc.get("warnings") or {}, {"change", "read"}, f"{where}: warnings")
    only_lists(doc, ("blank",), where)
    blank = set(doc.get("blank") or [])
    base = doc.get("base") or "envurl"
    variables = []
    for row in doc["variables"]:
        only_keys(row, {"key", "value", "type", "enabled"}, f"{where}: variables")
        key, value = row.get("key"), row.get("value", "")
        if not key or not isinstance(value, str):
            raise RecipeError(f"{where}: a variable has a key and a text value")
        kind = row.get("type", "default")
        secret = kind == "secret" or (names_secret(key) and value and not VARIABLE.search(value))
        if secret and key not in blank:
            raise RecipeError(f"{where}: {key} is a secret, so `blank` must list it")
        if key in blank and value:
            raise RecipeError(f"{where}: {key} must stay empty. A recipe folder holds no secrets.")
        variables.append({"key": key, "value": value, "type": kind,
                          "enabled": row.get("enabled", True)})
    names = {row["key"] for row in variables}
    pairs: dict[str, Environment] = {}
    for stack in doc["stacks"]:
        only_keys(stack, {"name", "production", "values", "environments"}, f"{where}: stacks")
        production = stack.get("production", False)
        if not stack.get("name") or not isinstance(production, bool) or not stack.get("environments"):
            raise RecipeError(f"{where}: a stack has a name, environments and maybe production")
        for entry in stack["environments"]:
            only_keys(entry, {"name", "values", "samples", "data"},
                      f"{where}: stack {stack['name']}: environments")
            name = f"{stack['name']}-{entry.get('name')}"
            if not entry.get("name") or name in pairs:
                raise RecipeError(f"{where}: an environment of {stack['name']} has no name or is twice")
            if production and (entry.get("samples") or entry.get("data")):
                raise RecipeError(
                    f"{where}: {name} is production, so it takes no samples or data. "
                    "Each user types a production value.")
            fill = {**(stack.get("values") or {}), **(entry.get("values") or {})}
            if unknown := set(fill) - names:
                raise RecipeError(f"{where}: {name} sets no such variable: {', '.join(sorted(unknown))}")
            if stored := sorted(set(fill) & blank):
                raise RecipeError(f"{where}: {name}: {', '.join(stored)} must stay empty")
            refuse_written_secrets(fill, f"{where}: {name}")
            refuse_written_secrets(entry.get("samples") or {}, f"{where}: {name}: samples")
            values = []
            for row in variables:
                value = str(fill.get(row["key"], row["value"]))
                value = value.replace("{environment}", str(entry["name"])).replace("{stack}", str(stack["name"]))
                values.append(dict(row, value=value))
            pairs[name] = Environment(name, str(stack["name"]), str(entry["name"]), production,
                                      tuple(values), entry.get("samples") or {}, entry.get("data") or {})
    wanted = doc.get("default") or {}
    default = f"{wanted.get('stack')}-{wanted.get('environment')}"
    if default not in pairs:
        raise RecipeError(f"{where}: default must name a stack and one of its environments")
    if pairs[default].production:
        raise RecipeError(f"{where}: the default environment is production. Choose a test environment.")
    component = re.compile(r"\{\{" + re.escape(base) + r"\}\}/([A-Za-z0-9_-]+)")
    components = {found[1]: row["key"] for row in variables
                  if (found := component.fullmatch(row["value"]))}
    warnings = doc.get("warnings") or {}
    refuse_written_secrets(doc.get("headers") or {}, f"{where}: headers", SECRET_HEADER)
    headers = tuple((str(key), str(value)) for key, value in (doc.get("headers") or {}).items())
    return Environments(default, pairs, base, components, frozenset(names),
                        warnings.get("change") or CHANGE_WARNING, warnings.get("read") or READ_NOTE,
                        headers)
