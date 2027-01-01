"""Read one recipe folder and refuse what cannot be used.

    environments.yaml   the stacks and environments (required)
    recipes/*.yaml      one recipe each (required)
    fragments.yaml      fields and steps that several recipes share
    requests.yaml       the name and folder of each request in the API client's collection
    checks.yaml         rules that stop or warn before a request is sent
    values.yaml         tables the expressions read as `lookup`
    tree.yaml           areas and processes that list the variants
    examples/*.yaml     payloads the recipes must reproduce
"""
from __future__ import annotations

import copy
import os
import re
import threading
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

import yaml

from hive.core.corpus import within
from hive.recipes import RecipeError, only_keys, only_lists
from hive.recipes.environments import Environments, parse_environments
from hive.recipes.expr import check_syntax
from hive.recipes.guard import SECRET_HEADER, refuse_secrets, refuse_written_secrets
from hive.recipes.proof import Key, coverage, prove
from hive.recipes.render import RESERVED

KINDS = ("text", "number", "date", "select", "boolean", "list", "table")
COLUMN_KINDS = ("text", "number", "date", "select", "boolean", "list")
LEVELS = ("stop", "check", "note")
RECIPE_KEYS = {"id", "order", "title", "summary", "form", "variants", "derived", "steps"}
COLUMN_KEYS = {"id", "label", "kind", "help", "options", "required", "required_when", "new_id",
               "new_id_when", "default", "default_expr", "now"}
FIELD_KEYS = (COLUMN_KEYS - {"required_when", "new_id_when"}) | {
    "columns", "rows", "default_for", "sample", "sample_for", "setting", "ask", "from_step", "only", "except"}
VARIANT_KEYS = {"id", "title", "summary", "values", "defaults", "samples"}
STEP_KEYS = {"id", "title", "why", "operation", "request", "body", "query", "headers", "optional", "each",
             "as", "when", "derived", "attributes", "only", "except", "post_response_vars", "request_vars",
             "sources", "docs", "flags"}
RULE_KEYS = {"id", "level", "when", "text", "step", "operation", "recipe", "for", "always"}
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
AREA_KEYS = {"id", "title", "processes"}
PROCESS_KEYS = {"id", "title", "entries"}
ENTRY_KEYS = {"title", "summary", "recipe", "variant"}
_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


@dataclass
class Folder:
    environments: Environments
    recipes: Mapping[str, dict]
    operations: tuple[dict, ...]
    collection: str
    rules: tuple[dict, ...]
    lookup: Mapping[str, Any]
    examples: tuple[dict, ...]
    tree: tuple[dict, ...] = ()
    _covered: dict[Key, list[dict]] | None = None
    _proofs: dict[tuple[str, str], dict] = field(default_factory=dict)

    def recipe(self, recipe_id: str) -> dict:
        if recipe_id not in self.recipes:
            raise RecipeError(f"no recipe {recipe_id!r}. The recipes are {', '.join(self.recipes)}")
        return self.recipes[recipe_id]

    def process_of(self, recipe_id: str, variant: str) -> tuple[dict, dict] | None:
        """(area, process) of the first entry of the tree that builds this variant."""
        for area in self.tree:
            for process in area["processes"]:
                for entry in process["entries"]:
                    if entry.get("recipe") == recipe_id and entry.get("variant") == variant:
                        return area, process
        return None

    def proof(self, recipe_id: str, variant: str) -> dict[str, dict]:
        """{step id: proof} of one variant, computed on first use."""
        if self._covered is None:
            self._covered = coverage(self.examples)
        key = (recipe_id, variant)
        if key not in self._proofs:
            self._proofs[key] = prove(self.recipe(recipe_id), variant, self._covered)
        return self._proofs[key]


def _plain(node: Any) -> Any:
    """YAML reads an unquoted date as a date object; a request body holds text."""
    if isinstance(node, dict):
        return {str(key): _plain(value) for key, value in node.items()}
    if isinstance(node, list):
        return [_plain(value) for value in node]
    if isinstance(node, datetime):
        return node.isoformat().replace("+00:00", "Z")
    if isinstance(node, date):
        return node.isoformat()
    return node


def _files(root: Path) -> Iterator[tuple[Path, os.stat_result]]:
    """The files of the folder that exist. A link is followed only once it is known to stay inside."""
    base = root.resolve()
    paths = [root / f"{name}.yaml"
             for name in ("environments", "fragments", "requests", "checks", "values", "tree")]
    for folder in ("recipes", "examples"):
        paths.extend(sorted((root / folder).glob("*.yaml")))
    for path in paths:
        where = path.relative_to(root).as_posix()
        try:
            if not within(path, base):
                raise RecipeError(f"{where}: links outside the recipe folder")
            if path.is_file():
                yield path, path.stat()
        # RuntimeError is how Python before 3.13 reports a link that leads to itself.
        except (OSError, RuntimeError) as error:
            raise RecipeError(f"{where}: cannot be read ({type(error).__name__})") from None


def _read(path: Path, root: Path) -> Any:
    where = path.relative_to(root).as_posix()
    try:
        doc = _plain(yaml.safe_load(path.read_text(encoding="utf-8")))
    except yaml.YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        # The parser's own message quotes the line, which may hold what must not be shown.
        raise RecipeError(f"{where}: not valid YAML" + (f" at line {mark.line + 1}" if mark else "")) from None
    except (OSError, UnicodeDecodeError) as error:
        raise RecipeError(f"{where}: cannot be read ({type(error).__name__})") from None
    refuse_secrets(doc, where)
    return doc


def _expand(recipe: dict, fragments: Mapping, where: str) -> dict:
    """Replace `use: <name>` in the form and the steps by the shared piece."""
    form: list[dict] = []
    for item in recipe.get("form") or []:
        if "use" not in item:
            form.append(item)
            continue
        piece = (fragments.get("form") or {}).get(item["use"])
        if piece is None:
            raise RecipeError(f"{where}: no form fragment {item['use']!r}")
        piece = copy.deepcopy(piece)
        defaults, changes = dict(item.get("defaults") or {}), dict(item.get("set") or {})
        for entry in piece:
            if entry["id"] in defaults:
                entry["default"] = defaults.pop(entry["id"])
            if entry["id"] in changes:
                entry.update(changes.pop(entry["id"]))
        if defaults or changes:
            raise RecipeError(f"{where}: fragment {item['use']} has no field "
                              f"{', '.join(sorted(set(defaults) | set(changes)))}")
        form.extend(piece)
    steps = []
    for item in recipe.get("steps") or []:
        if "use" in item:
            piece = (fragments.get("steps") or {}).get(item["use"])
            if piece is None:
                raise RecipeError(f"{where}: no step fragment {item['use']!r}")
            item = dict(copy.deepcopy(piece), **{k: v for k, v in item.items() if k != "use"})
        steps.append(item)
    return dict(recipe, form=form, steps=steps)


def _unique(entries: list, what: str, where: str) -> None:
    seen = set()
    for entry in entries:
        name = entry.get("id") if isinstance(entry, dict) else None
        if not isinstance(name, str) or not _ID.match(name):
            raise RecipeError(f"{where}: each {what} needs an id of letters, digits, _ . -")
        if name in seen:
            raise RecipeError(f"{where}: the {what} {name} is twice")
        seen.add(name)


def _check_derived(derived: Mapping | None, where: str) -> None:
    for name, rule in (derived or {}).items():
        if isinstance(rule, dict):
            if "expr" in rule:
                check_syntax(rule["expr"])
            only_lists(rule, ("first",), f"{where}: derived {name}")


def _check_field(entry: dict, kinds: tuple[str, ...], where: str) -> None:
    only_keys(entry, FIELD_KEYS if kinds == KINDS else COLUMN_KEYS, f"{where}: {entry['id']}")
    only_lists(entry, ("only", "except"), f"{where}: {entry['id']}")
    if entry.get("kind") not in kinds or not entry.get("label"):
        raise RecipeError(f"{where}: {entry['id']} needs a label and a kind of {', '.join(kinds)}")
    if entry["id"] in RESERVED:
        raise RecipeError(f"{where}: {entry['id']} is a reserved name")
    if any(not isinstance(option, dict) or "value" not in option for option in entry.get("options") or []):
        raise RecipeError(f"{where}: {entry['id']}: each option is a mapping with a value")
    new_id = entry.get("new_id")
    if isinstance(new_id, dict):
        only_keys(new_id, {"prefix", "digits", "offset"}, f"{where}: {entry['id']}: new_id")
    if new_id and not (isinstance(new_id, dict) and new_id.get("prefix") and isinstance(new_id.get("digits"), int)):
        raise RecipeError(f"{where}: {entry['id']}: new_id needs a prefix and digits")
    for key in ("default_expr", "new_id_when", "required_when"):
        if key in entry:
            check_syntax(entry[key])


def _check_recipe(recipe: dict, where: str) -> None:
    if unknown := set(recipe) - RECIPE_KEYS:
        raise RecipeError(f"{where}: unknown keys: {', '.join(sorted(unknown))}")
    if not _ID.match(str(recipe.get("id", ""))) or not recipe.get("title"):
        raise RecipeError(f"{where}: a recipe needs an id and a title")
    for key in ("form", "variants", "steps"):
        if not isinstance(recipe.get(key), list) or (key != "form" and not recipe[key]):
            raise RecipeError(f"{where}: {key} is a list")
    for key, what in (("form", "field"), ("variants", "variant"), ("steps", "step")):
        _unique(recipe[key], what, where)
    fields = {entry["id"]: entry for entry in recipe["form"]}
    _check_derived(recipe.get("derived"), where)
    for entry in recipe["form"]:
        _check_field(entry, KINDS, where)
        if entry["kind"] == "table":
            if not entry.get("columns"):
                raise RecipeError(f"{where}: the table {entry['id']} needs columns")
            _unique(entry["columns"], "column", where)
            for column in entry["columns"]:
                _check_field(column, COLUMN_KINDS, f"{where}: {entry['id']}")
    # A variant's `defaults` and `samples` are the field's default_for and sample_for, written at the variant.
    for variant in recipe["variants"]:
        only_keys(variant, VARIANT_KEYS, f"{where}: variant {variant['id']}")
        for key, target in (("defaults", "default_for"), ("samples", "sample_for")):
            for name, value in (variant.get(key) or {}).items():
                if name not in fields or variant["id"] in (fields[name].get(target) or {}):
                    raise RecipeError(f"{where}: variant {variant['id']}: {key}.{name} is not a field "
                                      f"or is given twice")
                fields[name][target] = dict(fields[name].get(target) or {}, **{variant["id"]: value})
    for step in recipe["steps"]:
        here = f"{where}: step {step['id']}"
        only_keys(step, STEP_KEYS, here)
        only_lists(step, ("only", "except"), here)
        only_keys(step.get("operation") or {}, {"method", "path"}, f"{here}: operation")
        only_keys(step.get("optional") or {}, {"label", "default"}, f"{here}: optional")
        refuse_written_secrets(step.get("headers") or {}, f"{here}: headers", SECRET_HEADER)
        refuse_written_secrets(step.get("query") or {}, f"{here}: query")
        operation = step.get("operation") or {}
        if operation.get("method") not in METHODS or not str(operation.get("path", "")).startswith("/"):
            raise RecipeError(f"{here}: operation needs a method and a path")
        if not step.get("title"):
            raise RecipeError(f"{here}: needs a title")
        if step.get("each") and fields.get(step["each"], {}).get("kind") != "table":
            raise RecipeError(f"{here}: each names no table field")
        if step.get("when"):
            check_syntax(step["when"])
        _check_derived(step.get("derived"), here)
        for attribute in step.get("attributes") or []:
            only_keys(attribute, {"name", "value", "target", "when", "only", "except"}, f"{here}: attribute")
            only_lists(attribute, ("only", "except"), f"{here}: attribute")
            if not attribute.get("name") or "value" not in attribute or not attribute.get("target"):
                raise RecipeError(f"{here}: an attribute needs a name, a value and a target")


def _rules(doc: Any) -> tuple[dict, ...]:
    only_keys(doc or {}, {"rules"}, "checks.yaml")
    rules = (doc or {}).get("rules") or []
    for position, rule in enumerate(rules):
        here = f"checks.yaml: rule {rule.get('id', position + 1)}"
        only_keys(rule, RULE_KEYS, here)
        only_lists(rule, ("recipe", "for"), here)
        if rule.get("level", "stop") not in LEVELS or not rule.get("when") or not rule.get("text"):
            raise RecipeError(f"{here}: needs when, text and a level of {', '.join(LEVELS)}")
        check_syntax(rule["when"])
        check_syntax(rule["text"], text=True)
        for loop in rule.get("for") or []:
            only_keys(loop, {"as", "in"}, f"{here}: for")
            if not loop.get("as") or not loop.get("in"):
                raise RecipeError(f"{here}: `for` needs as and in")
            check_syntax(loop["in"])
    return tuple(rules)


def _branches(entries: Any, known: set[str], below: str, where: str) -> list[dict]:
    """The areas of the tree, or the processes of one area: each with an id, a title and a list below it."""
    if not isinstance(entries, list) or not entries:
        raise RecipeError(f"{where}: is a list")
    _unique(entries, "entry", where)
    for entry in entries:
        here = f"{where}: {entry['id']}"
        only_keys(entry, known, here)
        if not entry.get("title") or not isinstance(entry.get(below), list) or not entry[below]:
            raise RecipeError(f"{here}: needs a title and {below}")
    return entries


def _tree(doc: Any, recipes: Mapping[str, dict]) -> tuple[dict, ...]:
    if not doc:
        return ()
    only_keys(doc, {"areas"}, "tree.yaml")
    areas = _branches(doc.get("areas"), AREA_KEYS, "processes", "tree.yaml: areas")
    for area in areas:
        where = f"tree.yaml: {area['id']}"
        for process in _branches(area["processes"], PROCESS_KEYS, "entries", where):
            for entry in process["entries"]:
                here = f"{where}: {process['id']}: {entry.get('title')}"
                only_keys(entry, ENTRY_KEYS, here)
                recipe_id, variant = entry.get("recipe"), entry.get("variant")
                if not entry.get("title"):
                    raise RecipeError(f"{here}: an entry needs a title")
                if "recipe" not in entry and "variant" not in entry:
                    if not entry.get("summary"):
                        raise RecipeError(f"{here}: an entry without a recipe needs a summary that says why")
                elif recipe_id not in recipes or variant not in [v["id"] for v in recipes[recipe_id]["variants"]]:
                    raise RecipeError(f"{here}: names no recipe and variant of this folder")
    return tuple(areas)


def read_folder(root: Path) -> Folder:
    """The folder at `root`, checked. Raises RecipeError naming the file at fault."""
    if not root.is_dir():
        raise RecipeError(f"{root.name} is not a directory")
    docs = {path.relative_to(root).as_posix(): _read(path, root) for path, _ in _files(root)}
    if not docs.get("environments.yaml"):
        raise RecipeError("environments.yaml is missing or empty")
    try:
        environments = parse_environments(docs["environments.yaml"], "environments.yaml")
        fragments = docs.get("fragments.yaml") or {}
        only_keys(fragments, {"form", "steps"}, "fragments.yaml")
        recipes = []
        for where, doc in docs.items():
            if where.startswith("recipes/"):
                if not isinstance(doc, dict):
                    raise RecipeError(f"{where}: not a mapping")
                recipe = _expand(doc, fragments, where)
                _check_recipe(recipe, where)
                recipes.append(recipe)
        if not recipes:
            raise RecipeError("recipes holds no *.yaml file")
        recipes.sort(key=lambda recipe: (recipe.get("order", 99), recipe["id"]))
        if len({recipe["id"] for recipe in recipes}) != len(recipes):
            raise RecipeError("two recipes have one id")
        requests = docs.get("requests.yaml") or {}
        only_keys(requests, {"collection", "operations"}, "requests.yaml")
        operations = tuple(requests.get("operations") or [])
        for row in operations:
            only_keys(row, {"method", "path", "name", "folder"}, "requests.yaml: operations")
            if not {"method", "path", "name"} <= set(row):
                raise RecipeError("requests.yaml: an operation needs method, path and name")
        examples = []
        for where, doc in docs.items():
            if where.startswith("examples/"):
                if not isinstance(doc, dict):
                    raise RecipeError(f"{where}: not a mapping")
                examples.append(dict(doc, file=where))
        by_id = {recipe["id"]: recipe for recipe in recipes}
        return Folder(environments, by_id, operations,
                      str(requests.get("collection") or ""), _rules(docs.get("checks.yaml")),
                      docs.get("values.yaml") or {}, tuple(examples), _tree(docs.get("tree.yaml"), by_id))
    except (KeyError, TypeError, AttributeError) as error:
        # A value of the wrong shape, such as a text where a mapping belongs.
        raise RecipeError(f"the folder has a value of the wrong shape ({type(error).__name__}: {error})") from None


_cache: dict[Path, tuple[tuple, Folder]] = {}
_lock = threading.Lock()


def load(root: Path) -> Folder:
    """`read_folder`, kept until a file of the folder changes."""
    signature = tuple((path.as_posix(), stat.st_mtime_ns, stat.st_size) for path, stat in _files(root))
    with _lock:
        held = _cache.get(root)
    if held and held[0] == signature:
        return held[1]
    folder = read_folder(root)
    with _lock:
        _cache[root] = (signature, folder)
    return folder
