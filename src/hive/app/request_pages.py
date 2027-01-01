"""The requests pages: the recipes of a member's projects and the exact request text of one variant.

They read and build through the same core as the connector tools, so the same input gives the same
text on both. Nothing here sends a request.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData
from starlette.responses import Response

from hive.recipes import RecipeError
from hive.recipes.build import (
    COMPUTED_FROM,
    VIEWS,
    build,
    check_inputs,
    describe,
    request_name,
    secret_variables,
)
from hive.recipes.export import (
    build_process,
    curl_script,
    file_name,
    postman_collection,
    postman_environment,
    process_collection,
)
from hive.recipes.guard import refuse_secrets
from hive.recipes.load import Folder, load
from hive.recipes.render import applies
from hive.recipes.template import as_text

from .request_tools import project_folder

SECTION = ("Requests", "Build request text to paste into an API client.", "No request recipes",
           "A project's recipes appear here once its client folder has them.")
MAX_ROWS = 200
# A table of MAX_ROWS rows sends several fields for each cell.
MAX_FIELDS = 10_000
EXPORTS = ("collection", "process", "environment")
CLEARED = "Your values were cleared, because you switched to or from a production environment."


@dataclass
class Row:
    origin: int | None
    """Which row of the recipe this one started as; None for a row a person added."""
    cells: dict[str, str] = field(default_factory=dict)
    """The cells a person filled in. The others take their defaults."""


@dataclass
class Inputs:
    """What a person gave on the page. Everything else takes the default of the recipe."""

    environment: str
    view: str = "variables"
    given: dict[str, str] = field(default_factory=dict)
    tables: dict[str, list[Row]] = field(default_factory=dict)
    counters: dict[str, str] = field(default_factory=dict)
    settings: dict[str, str] = field(default_factory=dict)
    variables: dict[str, str] = field(default_factory=dict)
    steps: dict[str, bool] = field(default_factory=dict)
    action: str = "build"
    notice: str = ""
    new_environment: bool = True

    def values(self, recipe: Mapping) -> dict[str, Any]:
        """The `values` of a build: the same mapping the connector tool takes."""
        out: dict[str, Any] = dict(self.given)
        for name, rows in self.tables.items():
            preset = _preset(recipe, name)
            built = []
            for row in rows:
                cells = dict(preset[row.origin]) if row.origin is not None and row.origin < len(preset) else {}
                for column, typed in row.cells.items():
                    if typed == "":
                        cells.pop(column, None)
                    else:
                        cells[column] = typed
                built.append(cells)
            out[name] = built
        return out


def _preset(recipe: Mapping, table: str) -> list[dict]:
    return next(entry for entry in recipe["form"] if entry["id"] == table).get("rows") or []


def _text(form: FormData, key: str) -> str:
    return str(form.get(key, "")).replace("\r\n", "\n")


def _typed(form: FormData, key: str, kind: str) -> str:
    if kind == "boolean":
        # A hidden field sends "off" before the checkbox, which sends "on" only when ticked.
        return "true" if "on" in form.getlist(key) else "false"
    return _text(form, key)


def _counters_of(described: Mapping) -> list[str]:
    out = []
    for entry in described["fields"]:
        out += [entry["counter"]] if "counter" in entry else []
        out += [column["counter"] for column in entry.get("columns", []) if "counter" in column]
    return list(dict.fromkeys(out))


def _rows(form: FormData, entry: Mapping, preset: list[dict], given: set[str]) -> list[Row]:
    table = entry["id"]
    emptied = set(map(str, form.getlist("emptied")))
    count = _text(form, f"rows.{table}")
    rows = []
    for position in range(min(int(count), MAX_ROWS) if count.isdigit() else 0):
        origin = _text(form, f"row.{table}.{position}.origin")
        row = Row(int(origin) if origin.isdigit() else None)
        for column in entry["columns"]:
            key = f"row.{table}.{position}.{column['id']}"
            if key not in form:
                continue
            typed = _typed(form, key, column["kind"])
            path = f"{table}.{position}.{column['id']}"
            if typed != _text(form, f"shownrow.{path}"):
                row.cells[column["id"]] = typed
            elif path in emptied:
                row.cells[column["id"]] = ""
            elif path in given:
                row.cells[column["id"]] = typed
            # Emptying a cell the recipe never filled changes nothing, so the cell keeps its default.
            if row.cells.get(column["id"]) == "" and (
                    row.origin is None or row.origin >= len(preset)
                    or preset[row.origin].get(column["id"]) in (None, "")):
                del row.cells[column["id"]]
        rows.append(row)
    return rows


def read_inputs(form: FormData, folder: Folder, recipe_id: str, variant: str) -> Inputs:
    """The inputs of a submitted page, with its button applied.

    A field counts as given when its text differs from what the page showed, or when an earlier
    submit gave it. So a default, a new id and the time now are computed again on every build, as
    they are for a caller of the tool who leaves them out.
    """
    environments = folder.environments
    recipe = folder.recipe(recipe_id)
    environment = _text(form, "environment") or environments.default
    described = describe(folder, recipe_id, variant, environment)
    view = _text(form, "view")
    action = _text(form, "action") or "build"
    inputs = Inputs(environment, view if view in VIEWS else "variables", action=action,
                    new_environment=False)
    given = set(map(str, form.getlist("given")))
    parsed: dict[str, list[Row]] = {}
    for entry in described["fields"]:
        name = entry["id"]
        if entry["kind"] == "table":
            parsed[name] = _rows(form, entry, _preset(recipe, name), given)
            if name in given or any(row.cells for row in parsed[name]):
                inputs.tables[name] = parsed[name]
        elif "setting" in entry:
            if typed := _text(form, f"setting.{entry['setting']}"):
                inputs.settings[entry["setting"]] = typed
        elif f"field.{name}" in form:
            typed = _typed(form, f"field.{name}", entry["kind"])
            if name in given or typed != _text(form, f"shown.{name}"):
                inputs.given[name] = typed
    for prefix in _counters_of(described):
        if typed := _text(form, f"counter.{prefix}").strip():
            inputs.counters[prefix] = typed
    for key in form:
        if key.startswith("variable.") and (typed := _text(form, key)):
            inputs.variables[key.removeprefix("variable.")] = typed
    for step in described["optional_steps"]:
        if f"step.{step['id']}" in form:
            inputs.steps[step["id"]] = "on" in form.getlist(f"step.{step['id']}")

    kind, _, target = action.partition(":")
    if kind == "reset":
        table, _, cell = target.partition(".")
        if target in inputs.given:
            del inputs.given[target]
        elif not cell:
            inputs.tables.pop(target, None)
        elif table in inputs.tables:
            position, _, column = cell.partition(".")
            if position.isdigit() and int(position) < len(inputs.tables[table]):
                inputs.tables[table][int(position)].cells.pop(column, None)
    elif kind == "add" and target in parsed and len(parsed[target]) < MAX_ROWS:
        inputs.tables[target] = [*parsed[target], Row(None)]
    elif kind == "remove":
        table, _, position = target.partition(":")
        if table in parsed and position.isdigit() and int(position) < len(parsed[table]):
            inputs.tables[table] = [row for number, row in enumerate(parsed[table]) if number != int(position)]
    elif action == "advance":
        for prefix in _counters_of(described):
            if typed := _text(form, f"next.{prefix}"):
                inputs.counters[prefix] = typed
        # A new id typed by hand was sent too, so it is given up for the next one.
        for entry in described["fields"]:
            if "counter" in entry:
                inputs.given.pop(entry["id"], None)
            for column in entry.get("columns", []):
                if "counter" in column:
                    for row in inputs.tables.get(entry["id"], []):
                        if row.cells.get(column["id"]):
                            del row.cells[column["id"]]

    if _text(form, "switched_production"):
        inputs.notice = CLEARED
    built_for = _text(form, "built_environment")
    if built_for in environments.all and built_for != environment:
        # Counters, settings and variables belong to one environment.
        inputs.counters, inputs.settings, inputs.variables = {}, {}, {}
        inputs.new_environment = True
        if environments.all[built_for].production != environments.get(environment).production:
            if inputs.given or inputs.tables:
                inputs.notice = CLEARED
            inputs.given, inputs.tables = {}, {}
    return inputs


def _echo(text: str) -> str:
    """A typed value as the page writes it back: one that looks like a secret is not kept."""
    try:
        refuse_secrets(text, "value")
    except RecipeError:
        return ""
    return text


def _shown(value: Any) -> str:
    if isinstance(value, list):
        return "\n".join(map(_shown, value))
    return as_text(value)


def _options(entry: Mapping, value: str) -> list[dict]:
    options = [{"value": as_text(option["value"]), "label": option["label"]} for option in entry["options"]]
    if value not in [option["value"] for option in options]:
        options.insert(0, {"value": value, "label": value or "Not set"})
    return options


def _control(entry: Mapping, typed: str | None, computed: Any, *, emptied: bool = False) -> dict:
    value = _echo(typed) if typed is not None and not emptied else _shown(computed)
    source = entry.get("from", "")
    out = {"id": entry["id"], "label": entry["label"], "kind": entry["kind"], "value": value,
           "required": entry["required"], "help": entry.get("help", ""), "given": typed is not None,
           "emptied": emptied, "source": source if source in COMPUTED_FROM else "",
           "lines": entry["kind"] == "list" or "\n" in value}
    if entry.get("options"):
        out["options"] = _options(entry, value)
    return out


def form_view(folder: Folder, recipe: Mapping, described: Mapping, inputs: Inputs,
              built: Mapping | None) -> dict:
    """The controls of the page, each showing the value the requests hold."""
    computed = built["values"] if built else {}
    fields, tables = [], []
    for entry in described["fields"]:
        name = entry["id"]
        if entry["kind"] == "table":
            preset = _preset(recipe, name)
            typed_rows = inputs.tables.get(name)
            if typed_rows is None:
                typed_rows = [Row(position) for position in range(len(preset))]
            held = computed.get(name) or entry.get("default") or []
            rows = []
            for position, row in enumerate(typed_rows):
                values = held[position] if position < len(held) else {}
                cells = []
                for column in entry["columns"]:
                    typed, sent = row.cells.get(column["id"]), values.get(column["id"])
                    cells.append(_control(column, typed, sent,
                                          emptied=typed == "" and sent not in (None, "")))
                rows.append({"origin": row.origin, "cells": cells})
            tables.append({"id": name, "label": entry["label"], "help": entry.get("help", ""),
                           "rows": rows, "given": name in inputs.tables})
        elif "setting" in entry:
            control = _control(entry, inputs.settings.get(entry["setting"]), "")
            fields.append(dict(control, setting=entry["setting"]))
        else:
            fields.append(_control(entry, inputs.given.get(name),
                                   computed.get(name, entry.get("default"))))
    env = folder.environments.get(inputs.environment)
    secret = secret_variables(env)
    # Only what the fields of the page hold: a secret forced into the form, or a text that looks like
    # one, must not come back inside the default of another field.
    entered = {row["key"]: _echo(inputs.variables.get(row["key"], ""))
               for row in env.values if row["key"] not in secret}
    resolved = env.resolved(entered)
    return {
        "fields": fields, "tables": tables,
        "counters": [{"prefix": prefix, "value": _echo(inputs.counters.get(prefix, ""))}
                     for prefix in _counters_of(described)],
        "steps": [dict(step, on=inputs.steps.get(step["id"], step["on"]))
                  for step in described["optional_steps"]],
        "variables": [{"name": name, "value": value, "default": resolved.get(name, "")}
                      for name, value in entered.items()],
    }


def _request_view(folder: Folder, recipe: Mapping, request: Mapping) -> dict:
    step = next(step for step in recipe["steps"] if step["id"] == request["id"])
    return dict(request, has_body=step.get("body") is not None,
                header_text="\n".join(f"{key}: {value}" for key, value in request["headers"].items()))


def _about(folder: Folder, entry: Mapping) -> list[str]:
    """The words a search of the listing matches for one entry."""
    words = [entry.get("title", ""), entry.get("summary", "")]
    if "recipe" not in entry:
        return words
    recipe = folder.recipes[entry["recipe"]]
    variant = next(v for v in recipe["variants"] if v["id"] == entry["variant"])
    words += [recipe["id"], recipe["title"], recipe.get("summary", ""),
              variant["id"], variant.get("title", ""), variant.get("summary", "")]
    for step in recipe["steps"]:
        if applies(step, entry["variant"]) and (named := request_name(folder, step)):
            words += [*named["folder"], named["name"]]
    return words


def listing(folder: Folder, words: list[str]) -> dict:
    """The tree of one project, then the variants the tree does not list. A search keeps the entries
    whose titles, summaries or collection request names hold every word."""

    def matches(*texts: str) -> bool:
        text = " ".join(str(part) for part in texts).casefold()
        return all(word in text for word in words)

    def entry_view(entry: Mapping) -> dict:
        summary = entry.get("summary")
        if not summary and "recipe" in entry:
            recipe = folder.recipes[entry["recipe"]]
            variant = next(v for v in recipe["variants"] if v["id"] == entry["variant"])
            summary = variant.get("summary") or recipe.get("summary")
        return dict(entry, summary=" ".join(str(summary or "").split()))

    listed: set[tuple[str, str]] = set()
    areas = []
    for area in folder.tree:
        processes = []
        for process in area["processes"]:
            entries = []
            for entry in process["entries"]:
                if "recipe" in entry:
                    listed.add((entry["recipe"], entry["variant"]))
                if matches(area["title"], process["title"], *_about(folder, entry)):
                    entries.append(entry_view(entry))
            if entries:
                processes.append({"title": process["title"], "entries": entries})
        if processes:
            areas.append({"title": area["title"], "processes": processes,
                          "count": sum(len(process["entries"]) for process in processes)})
    others = []
    for recipe in folder.recipes.values():
        for variant in recipe["variants"]:
            if (recipe["id"], variant["id"]) in listed:
                continue
            entry = {"title": f"{recipe['title']}: {variant.get('title', variant['id'])}",
                     "recipe": recipe["id"], "variant": variant["id"]}
            if matches(*_about(folder, entry)):
                others.append(entry_view(entry))
    return {"areas": areas, "others": others}


def _download(name: str, content: Mapping) -> Response:
    return Response(json.dumps(content, indent=2, ensure_ascii=False) + "\n", media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


def export(folder: Folder, recipe: Mapping, variant: str, inputs: Inputs) -> Response:
    """The file of one export button. Raises RecipeError when it cannot be made."""
    environment, values = inputs.environment, inputs.values(recipe)
    # The environment file is not built from the values, so nothing else would refuse a secret.
    check_inputs(folder, folder.environments.get(environment), values=values, settings=inputs.settings,
                 counters=inputs.counters, variables=inputs.variables)
    if inputs.action == "environment":
        name = file_name(environment, suffix=".postman_environment.json")
        return _download(name, postman_environment(folder, environment, inputs.variables))
    if inputs.action == "process":
        found = folder.process_of(recipe["id"], variant)
        if found is None:
            raise RecipeError("the tree lists this variant in no process")
        area, process = found
        variants = build_process(
            folder, process, environment, counters=inputs.counters, settings=inputs.settings,
            variables=inputs.variables,
            own=(recipe["id"], variant, {"values": values, "steps": inputs.steps}))
        name = file_name(area["id"], process["id"], suffix=".postman_collection.json")
        return _download(name, process_collection(folder, f"{area['title']} - {process['title']}", variants))
    built = build(folder, recipe["id"], variant, environment, values=values, counters=inputs.counters,
                  settings=inputs.settings, steps=inputs.steps, variables=inputs.variables)
    name = file_name(recipe["id"], variant, suffix=".postman_collection.json")
    return _download(name, postman_collection(folder, built))


def register_request_pages(
    app: FastAPI, clients_dir: str, *,
    reader: Callable[[Request], Any], shell: Callable[..., Response],
    csrf_matches: Callable[[Request, str], bool],
) -> None:
    root = Path(clients_dir).expanduser()

    @app.get("/requests")
    @app.get("/projects/{project}/requests")
    def requests_view(request: Request, q: str = Query("", max_length=200)) -> Response:
        found = reader(request)
        if isinstance(found, Response):
            return found
        user, context, scope = found
        words = q.casefold().split()
        groups = []
        for client in scope:
            try:
                path = project_folder(root, client)
                if path is None:
                    continue
                groups.append({"client": client, **listing(load(path), words)})
            except RecipeError as error:
                groups.append({"client": client, "problem": f"The recipes cannot be used: {error}"})
        found_any = any(group.get("problem") or group["areas"] or group["others"] for group in groups)
        return shell(request, user, "requests.html", section="requests", **context, groups=groups,
                     found=found_any, recipes=bool(groups), query=q.strip())

    def recipe_page(request: Request, recipe_id: str, variant: str, environment: str,
                    form: FormData | None) -> Response:
        # The reader refuses a project the person is no member of, before its folder is looked at.
        found = reader(request)
        if isinstance(found, Response):
            return found
        user, context, _ = found
        if form is not None and not csrf_matches(request, _text(form, "csrf")):
            return Response(status_code=403)
        project = request.path_params["project"]
        page = {"section": "requests", **context, "slug": project, "recipe_id": recipe_id}
        try:
            path = project_folder(root, project)
            if path is None:
                return Response(status_code=404)
            folder = load(path)
        except RecipeError as error:
            return shell(request, user, "request.html", 500, **page,
                         unusable=f"The recipes cannot be used: {error}")
        recipe = folder.recipes.get(recipe_id)
        if recipe is None:
            return Response(status_code=404)
        variants = [entry["id"] for entry in recipe["variants"]]
        variant = variant or variants[0]
        if variant not in variants:
            return Response(status_code=404)
        try:
            inputs = (read_inputs(form, folder, recipe_id, variant) if form is not None
                      else Inputs(environment or folder.environments.default))
            described = describe(folder, recipe_id, variant, inputs.environment)
        except RecipeError as error:
            return shell(request, user, "request.html", 422, **page, unusable=str(error))

        problem = ""
        if inputs.action in EXPORTS:
            try:
                return export(folder, recipe, variant, inputs)
            except RecipeError as error:
                problem = f"No file was made: {error}"
        built = curl = None
        try:
            built = build(folder, recipe_id, variant, inputs.environment, values=inputs.values(recipe),
                          counters=inputs.counters, settings=inputs.settings, steps=inputs.steps,
                          variables=inputs.variables, view=inputs.view)
            if not built["blocked"]:
                curl = curl_script(folder, built, inputs.variables)
        except RecipeError as error:
            problem = str(error)
        in_tree = folder.process_of(recipe_id, variant)
        process = None
        if in_tree:
            area, entry = in_tree
            count = sum("recipe" in row for row in entry["entries"])
            process = {"title": f"{area['title']} / {entry['title']}", "count": count}
        environments = folder.environments
        return shell(
            request, user, "request.html", 422 if problem else 200, **page,
            recipe_title=recipe["title"], summary=described["summary"], variant=variant,
            variants=[{"id": v["id"], "title": v.get("title", v["id"]),
                       "query": urlencode({"variant": v["id"], "environment": inputs.environment})}
                      for v in recipe["variants"]],
            environments=[{"name": env.name, "label": env.label} for env in environments.all.values()],
            environment=inputs.environment, production=environments.get(inputs.environment).production,
            view=inputs.view, form=form_view(folder, recipe, described, inputs, built), built=built,
            requests=[_request_view(folder, recipe, row) for row in built["requests"]] if built else [],
            curl=curl, problem=problem, notice=inputs.notice, process=process,
            new_environment=inputs.new_environment,
        )

    @app.get("/projects/{project}/requests/{recipe}")
    def recipe_view(request: Request, recipe: str, variant: str = "", environment: str = "") -> Response:
        return recipe_page(request, recipe, variant, environment, None)

    @app.post("/projects/{project}/requests/{recipe}")
    async def recipe_build(request: Request, recipe: str, variant: str = "") -> Response:
        # Typed values travel in the body of a POST, so that they stay out of addresses and logs.
        form = await request.form(max_fields=MAX_FIELDS)
        return await run_in_threadpool(recipe_page, request, recipe, variant, "", form)
