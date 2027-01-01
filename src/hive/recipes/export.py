"""Built requests as files to import or run: Postman environment, Postman collection, curl script.

Each one writes out what `build` returned, so it holds the same text as the requests page and the
connector tools. Nothing here opens a connection.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from hive.recipes import RecipeError
from hive.recipes.build import build, check_inputs, check_variables, secret_variables
from hive.recipes.environments import VARIABLE
from hive.recipes.guard import names_secret
from hive.recipes.load import Folder
from hive.recipes.proof import get_path

SCHEMA = "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"
# Assigning one of these in a script would change how the shell itself finds and runs curl.
_SHELL_OWN = {"PATH", "HOME", "IFS", "SHELL", "USER", "LOGNAME", "PWD", "OLDPWD", "TERM", "LANG", "UID",
              "EUID", "PPID", "TMPDIR", "HOSTNAME", "RANDOM", "SECONDS", "LINENO", "OPTIND", "OPTARG",
              "BASH", "ENV", "CDPATH", "PS1", "PS2", "PS4"}
_PUBLISH = [
    "function publish(name, path, from) {",
    '  var value = path.replace(/\\[(\\d+)\\]/g, ".$1").replace(/^\\./, "").split(".").reduce(function (node, key) {',
    "    return node === undefined || node === null ? undefined : node[key];",
    "  }, from);",
    '  if (value !== undefined && value !== null && value !== "") pm.collectionVariables.set(name, String(value));',
    "}",
]


def file_name(*parts: str, suffix: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9_.-]+", "-", "-".join(parts)).strip("-.")
    return (stem or "hive") + suffix


def _line(text: Any) -> str:
    return " ".join(str(text).split())


def _ready(built: Mapping) -> None:
    if built["blocked"]:
        raise RecipeError("the requests are blocked. Do what the stop checks say, then export.")


def postman_environment(folder: Folder, environment: str = "",
                        variables: Mapping[str, str] | None = None) -> dict:
    """Every variable of an environment. A secret one is empty: the API client holds it."""
    env = folder.environments.get(environment or folder.environments.default)
    typed = {name: str(value) for name, value in (variables or {}).items() if value}
    check_variables(folder, env, typed)
    secret = secret_variables(env)
    return {
        "id": str(uuid5(NAMESPACE_URL, f"hive-environment:{env.name}")),
        "name": env.label,
        "values": [{"key": row["key"],
                    "value": "" if row["key"] in secret else typed.get(row["key"], row["value"]),
                    "type": row["type"], "enabled": row["enabled"]} for row in env.values],
        "_postman_variable_scope": "environment",
        "_postman_exported_using": "Hive",
    }


def _body(request: Mapping) -> Any:
    return None if request["body"] is None else json.loads(request["body"])


def _given_by_chain(folder: Folder, built: Mapping) -> dict[str, str]:
    """{name: value a step sends} of the variables an earlier step gives a later one. It is what a
    later request holds until the response of that step replaces it."""
    steps = {step["id"]: step for step in folder.recipe(built["recipe"])["steps"]}
    out: dict[str, str] = {}
    for request in built["requests"]:
        step, body = steps[request["id"]], _body(request)
        paths = {name: path.rsplit(".", 1)[-1]
                 for name, path in (step.get("post_response_vars") or {}).items()}
        paths |= step.get("request_vars") or {}
        for name, path in paths.items():
            value = get_path(body, path)
            if isinstance(value, str | int | float) and value != "":
                out.setdefault(name, str(value))
    return out


def _texts(request: Mapping) -> list[str]:
    return [request["url"], *map(str, request["headers"].values()), request["body"] or ""]


def _postman_url(url: str) -> dict:
    address, _, query = url.partition("?")
    found = re.match(r"^(\{\{\w+\}\}|[^/]+//[^/]+|)(.*)$", address)
    assert found  # every group may be empty
    out = {"raw": url, "host": [found[1]], "path": found[2].removeprefix("/").split("/")}
    if query:
        out["query"] = [{"key": key, "value": value}
                        for key, _, value in (part.partition("=") for part in query.split("&"))]
    return out


def _script(step: Mapping) -> list[dict]:
    """The test script that keeps the values a later request uses, from the response and the body sent."""
    calls = []
    for source, key in (("response", "post_response_vars"), ("sent", "request_vars")):
        calls += [f"publish({json.dumps(name)}, {json.dumps(path)}, {source});"
                  for name, path in (step.get(key) or {}).items()]
    if not calls:
        return []
    read = ["var response = {};", "try { response = pm.response.json(); } catch (error) {}",
            "var sent = {};", "try { sent = JSON.parse(pm.request.body.raw); } catch (error) {}"]
    return [{"listen": "test", "script": {"type": "text/javascript", "exec": read + _PUBLISH + calls}}]


def _items(folder: Folder, built: Mapping) -> list[dict]:
    steps = {step["id"]: step for step in folder.recipe(built["recipe"])["steps"]}
    out = []
    for request in built["requests"]:
        about = [request["why"]]
        if production := request["production"]:
            about.append(f"{'WARNING' if production['kind'] == 'warning' else 'NOTE'}: {production['text']}")
        if named := request["request"]:
            about.append("Collection request: " + " / ".join([named["collection"], *named["folder"], named["name"]]))
        if request["proof"]:
            about.append(request["proof"]["label"] + ".")
        entry: dict[str, Any] = {
            "method": request["method"],
            "header": [{"key": key, "value": str(value)} for key, value in request["headers"].items()],
            "url": _postman_url(request["url"]),
            "description": "\n\n".join(filter(None, about)),
        }
        if request["body"] is not None:
            entry["body"] = {"mode": "raw", "raw": request["body"], "options": {"raw": {"language": "json"}}}
        item: dict[str, Any] = {"name": f"{request['step']}. {request['title']}", "request": entry}
        if event := _script(steps[request["id"]]):
            item["event"] = event
        out.append(item)
    return out


def _variables(folder: Folder, built: Mapping, into: dict[str, str]) -> None:
    """The collection variables: what the chain gives, and an empty one for a value no environment holds."""
    for name, value in _given_by_chain(folder, built).items():
        into.setdefault(name, value)
    for request in built["requests"]:
        for text in _texts(request):
            for name in VARIABLE.findall(text):
                if name not in folder.environments.names:
                    into.setdefault(name, "")


def _collection(name: str, about: list[str], variables: Mapping[str, str], items: list[dict]) -> dict:
    return {
        "info": {"name": name, "description": "\n\n".join(filter(None, about)), "schema": SCHEMA},
        # A collection variable travels with the file, so it must never be where a token or key goes.
        "variable": [{"key": key, "value": value} for key, value in variables.items() if not names_secret(key)],
        "item": items,
    }


def _run_note(folder: Folder, environment: str) -> str:
    env = folder.environments.get(environment)
    return (f"Select the environment {env.label} and run the requests in order: "
            "a later request uses what an earlier one gives. Made by Hive, which sends nothing.")


def postman_collection(folder: Folder, built: Mapping) -> dict:
    """The requests of one build as a Postman collection. Build it in the `variables` view, so that
    the environment file gives the values."""
    _ready(built)
    variables: dict[str, str] = {}
    _variables(folder, built, variables)
    name = built["title"] + (" (production)" if built["production"] else "")
    if folder.collection:
        name = f"{folder.collection} - {name}"
    checks = [f"- {check['kind']}: {check['text']}" for check in built["checks"]]
    return _collection(name, [_run_note(folder, built["environment"]), "Checks:\n" + "\n".join(checks)],
                       variables, _items(folder, built))


@dataclass(frozen=True)
class Process:
    ready: list[tuple[Mapping, dict]]
    """(entry of the tree, its build) of each variant that builds."""
    left_out: list[tuple[str, str]]
    """(entry title, why) of each variant that does not."""


def build_process(folder: Folder, process: Mapping, environment: str = "", *,
                  own: tuple[str, str, Mapping[str, Any]] | None = None,
                  counters: Mapping[str, Any] | None = None, settings: Mapping[str, str] | None = None,
                  variables: Mapping[str, str] | None = None, now: datetime | None = None) -> Process:
    """Every variant of a process with its defaults, each taking new ids after the one before.

    `own` is (recipe, variant, build arguments) of the variant a person filled in."""
    # A variant that does not build is named and left out. A refused input must refuse the whole
    # file instead, so it is checked before the first variant.
    check_inputs(folder, folder.environments.get(environment or folder.environments.default),
                 values=own[2].get("values") or {} if own else {}, settings=settings or {},
                 counters=counters or {}, variables=variables or {})
    left = dict(counters or {})
    ready: list[tuple[Mapping, dict]] = []
    left_out: list[tuple[str, str]] = []
    for entry in process["entries"]:
        if "recipe" not in entry:
            continue
        typed = own[2] if own and (entry["recipe"], entry["variant"]) == own[:2] else {}
        try:
            built = build(folder, entry["recipe"], entry["variant"], environment, counters=left,
                          settings=settings, variables=variables, now=now, **typed)
        except RecipeError as error:
            left_out.append((entry["title"], str(error)))
            continue
        if built["blocked"]:
            left_out.append((entry["title"], next(c["text"] for c in built["checks"] if c["kind"] == "stop")))
            continue
        left.update(built["next_counters"])
        ready.append((entry, built))
    return Process(ready, left_out)


def process_collection(folder: Folder, name: str, built: Process) -> dict:
    """One Postman collection with a folder for each variant of a process that builds."""
    if not built.ready:
        raise RecipeError("no variant of this process builds with its default values")
    environment = built.ready[0][1]["environment"]
    variables: dict[str, str] = {}
    folders = []
    for entry, one in built.ready:
        _variables(folder, one, variables)
        folders.append({"name": entry["title"], "description": one["title"], "item": _items(folder, one)})
    about = [_run_note(folder, environment)]
    if built.left_out:
        about.append("Left out:\n" + "\n".join(f"- {title}: {why}" for title, why in built.left_out))
    if folder.environments.get(environment).production:
        name += " (production)"
    return _collection(name, about, variables, folders)


def _quoted(text: str) -> str:
    """One shell word that nothing expands."""
    return "'" + text.replace("'", "'\\''") + "'"


def _word(text: str, names: Mapping[str, str]) -> str:
    """One shell word in which each `{{x}}` is its shell variable and nothing else expands."""
    # A line break inside a header argument would add a header.
    text = re.sub(r"[\r\n]+", " ", text)
    if not VARIABLE.search(text):
        return _quoted(text)
    escaped = re.sub(r'[\\$`"]', r"\\\g<0>", text)
    return '"' + VARIABLE.sub(lambda found: "${" + names[found[1]] + "}", escaped) + '"'


def _heredoc(body: str, names: Mapping[str, str]) -> str:
    escaped = re.sub(r"[\\$`]", r"\\\g<0>", body)
    return VARIABLE.sub(lambda found: "${" + names[found[1]] + "}", escaped)


def _shell_names(variables: list[str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for name in variables:
        shell = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", name).upper()
        if shell in _SHELL_OWN or shell.startswith(("BASH_", "LC_")):
            shell = f"API_{shell}"
        while shell in out.values():
            shell += "_2"
        out[name] = shell
    return out


def curl_script(folder: Folder, built: Mapping, variables: Mapping[str, str] | None = None) -> str:
    """The requests of one build as curl commands, with the values they read set at the top."""
    _ready(built)
    env = folder.environments.get(built["environment"])
    typed = {name: str(value) for name, value in (variables or {}).items() if value}
    check_variables(folder, env, typed)
    secret = secret_variables(env)
    held = {row["key"]: row["value"] for row in env.values if row["value"]} | typed
    given = _given_by_chain(folder, built)
    uses: dict[str, Mapping] = {}
    for request in built["requests"]:
        for use in request["uses"]:
            uses.setdefault(use["name"], use)

    # A variable that reads another one is set after it.
    order: list[str] = []
    seen: set[str] = set()

    def need(name: str) -> None:
        if name in seen:
            return
        seen.add(name)
        if name not in secret:
            for inner in VARIABLE.findall(held.get(name, "")):
                need(inner)
        order.append(name)

    for request in built["requests"]:
        for text in _texts(request):
            for name in VARIABLE.findall(text):
                need(name)
    names = _shell_names(order)

    lines = ["#!/usr/bin/env bash", f"# {_line(built['title'])}", f"# Environment {_line(env.label)}."]
    if env.production:
        lines.append("# This is production. A warning stands before each request that changes data.")
    lines.append("# Set the values below, then run the commands one by one and read each response.")
    lines.append("# This file only holds requests. Nothing runs by itself.")
    lines.append("")
    for name in order:
        shell = names[name]
        if name in secret or (names_secret(name) and name not in uses):
            lines.append(f"{shell}={_quoted(f'<{name}>')}  # type it here; never commit or share it")
        elif use := uses.get(name):
            value = given.get(name) or f"<{name}>"
            lines.append(f"{shell}={_quoted(value)}  # after step {use['step']}: {_line(use['at'])} of its "
                         f"{use['from']}")
        elif name in held:
            lines.append(f"{shell}={_word(held[name], names)}")
        else:
            lines.append(f"{shell}={_quoted(f'<{name}>')}  # {_line(env.label)} gives no value")

    steps = {step["id"]: step for step in folder.recipe(built["recipe"])["steps"]}
    for request in built["requests"]:
        path = steps[request["id"]]["operation"]["path"]
        lines += ["", f"# {request['step']}. {_line(request['title'])} ({request['method']} {_line(path)})"]
        if production := request["production"]:
            kind = "WARNING" if production["kind"] == "warning" else "NOTE"
            lines.append(f"# {kind}: {_line(production['text'])}")
        command = [f"curl -sS -X {request['method']} {_word(request['url'], names)}"]
        command += [f"  -H {_word(f'{key}: {value}', names)}" for key, value in request["headers"].items()]
        if request["body"] is None:
            lines.append(" \\\n".join(command))
        else:
            command.append("  --data-binary @- <<JSON")
            lines += [" \\\n".join(command), _heredoc(request["body"], names), "JSON"]
    return "\n".join(lines) + "\n"
