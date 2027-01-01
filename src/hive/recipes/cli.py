"""`hive recipes check <folder>`: refuse a request recipe folder before a server reads it."""
from __future__ import annotations

import argparse
import sys
from collections.abc import Mapping
from typing import Any

from hive.core.corpus import require_dir
from hive.recipes import RecipeError
from hive.recipes.build import build, describe
from hive.recipes.load import Folder, read_folder
from hive.recipes.proof import check_example
from hive.recipes.render import requests

_PROBE = {"number": 1, "date": "2031-02-03", "boolean": True, "list": ["SAMPLE"]}


def _probe(field: Mapping) -> Any:
    if field["kind"] == "select" and field.get("options"):
        return field["options"][0]["value"]
    return _PROBE.get(field["kind"], "SAMPLE")


def _build_filled(folder: Folder, recipe: Mapping, variant: str, environment: str) -> None:
    """Build with every required value given, so that each rule of checks.yaml is evaluated."""
    described = describe(folder, recipe["id"], variant, environment)
    form = {field["id"]: field for field in recipe["form"]}
    values: dict[str, Any] = {}
    counters: dict[str, int] = {}
    settings: dict[str, str] = {}
    for field in described["fields"]:
        if field["kind"] == "table":
            # A column that always takes a new id is left to its counter.
            values[field["id"]] = [{column["id"]: _probe(column) for column in form[field["id"]]["columns"]
                                    if not column.get("new_id") or column.get("new_id_when")}]
            counters |= {column["counter"]: 1 for column in field["columns"] if "counter" in column}
        elif "counter" in field:
            counters[field["counter"]] = 1
        elif "setting" in field:
            settings[field["setting"]] = "SAMPLE"
        elif field["required"] and field.get("default") in (None, ""):
            values[field["id"]] = _probe(field)
    build(folder, recipe["id"], variant, environment, values=values, counters=counters,
          settings=settings, steps={step["id"]: True for step in described["optional_steps"]})


def problems_of(folder: Folder) -> list[str]:
    problems: list[str] = []
    for recipe in folder.recipes.values():
        every = {step["id"]: True for step in recipe["steps"] if step.get("optional")}
        for variant in recipe["variants"]:
            here = f"recipe {recipe['id']}, variant {variant['id']}"
            try:
                requests(recipe, variant["id"], {}, every,
                         {"env": {"name": "", "data": {}}, "lookup": folder.lookup, "settings": {}})
                for name in folder.environments.all:
                    _build_filled(folder, recipe, variant["id"], name)
            except (RecipeError, KeyError, TypeError, ValueError, AttributeError) as error:
                problems.append(f"{here}: {error}")
        for step in recipe["steps"]:
            operation = step["operation"]
            named = [row for row in folder.operations
                     if row["method"] == operation["method"] and row["path"] == operation["path"]
                     and step.get("request") in (None, row["name"])]
            if folder.operations and len(named) != 1:
                problems.append(f"recipe {recipe['id']}, step {step['id']}: requests.yaml has "
                                f"{len(named)} entries for {operation['method']} {operation['path']}, "
                                f"not one")
    for example in folder.examples:
        body = {key: value for key, value in example.items() if key != "file"}
        problems += [f"{example['file']}: {problem}" for problem in check_example(body, folder.recipes)]
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hive recipes", description="Request recipe folders.")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="check a folder, its recipes and its examples")
    check.add_argument("folder", help="a recipe folder, such as clients/<project>/requests")
    args = parser.parse_args(argv)
    root = require_dir(args.folder, setting="folder", what="the request recipes")
    try:
        folder = read_folder(root)
    except RecipeError as error:
        print(error, file=sys.stderr)
        return 1
    problems = problems_of(folder)
    for problem in problems:
        print(problem, file=sys.stderr)
    variants = sum(len(recipe["variants"]) for recipe in folder.recipes.values())
    print(f"{len(folder.recipes)} recipes, {variants} variants, {len(folder.environments.all)} "
          f"environments, {len(folder.examples)} examples: "
          + (f"{len(problems)} problems" if problems else "all pass"))
    return 1 if problems else 0
