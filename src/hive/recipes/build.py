"""The request text of one recipe variant on one environment, with what to do before it is sent.

Nothing here opens a connection: a person pastes the text into their own API client.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from hive.recipes import RecipeError
from hive.recipes.environments import VARIABLE, Environment
from hive.recipes.expr import ExpressionError, evaluate, fill
from hive.recipes.guard import names_secret, refuse_secrets
from hive.recipes.load import Folder
from hive.recipes.proof import label, norm, under
from hive.recipes.render import (
    Request,
    applies,
    fields_of,
    form_context,
    requests,
    static_default,
    steps_of,
    variant_of,
)
from hive.recipes.template import as_text, coerce, is_empty, leaf_paths, refs

VIEWS = ("variables", "values")
_RANK = {"stop": 0, "check": 1, "note": 2}
_FIELD_TEXT = {
    "sheet": "No real payload proves this field in this variant. The mapping gives it.",
    "documented": "No real payload proves this field in this variant. Documentation gives it.",
    "none": "No payload and no document proves this field.",
    "absent": "The real payload has this field. This body does not send it.",
    "unaudited": "The proof did not cover this field. The body with the default values does not send it.",
}


_FROM = {"sample": "a test value of the environment", "setting": "a setting you give",
         "counter": "a counter you give", "now": "the time now", "ask": "you give it",
         "default": "the recipe"}
# The sources whose value is worked out anew, so that it can differ from one build to the next.
COMPUTED_FROM = (_FROM["sample"], _FROM["counter"], _FROM["now"])
_MISSING = object()


def _counter(value: Any, prefix: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not str(value).isdigit():
        raise RecipeError(f"the counter {prefix} is the next free number, such as 120")
    return int(value)


@dataclass
class _Ids:
    """Hands out new ids from the next free number of each prefix."""

    counters: Mapping[str, Any]

    def __post_init__(self) -> None:
        self.row_used: dict[str, int] = {}
        self.given_out: list[tuple[str, int, str]] = []

    def take(self, spec: Mapping, offset: int) -> str:
        prefix = spec["prefix"]
        number = _counter(self.counters.get(prefix), prefix)
        if number is None:
            return ""
        digits = str(number + offset)
        if len(digits) > spec["digits"]:
            return ""
        new = prefix + digits.zfill(spec["digits"])
        self.given_out.append((prefix, number + offset, new))
        return new

    def for_row(self, spec: Mapping) -> str:
        offset = self.row_used.get(spec["prefix"], 0)
        self.row_used[spec["prefix"]] = offset + 1
        return self.take(spec, offset)

    def for_field(self, spec: Mapping) -> str:
        return self.take(spec, self.row_used.get(spec["prefix"], 0) + spec.get("offset", 0))

    def following(self, requests_text: str) -> dict[str, int]:
        """The next free number of each prefix whose ids the requests use."""
        out: dict[str, int] = {}
        for prefix, number, new in self.given_out:
            if new in requests_text:
                out[prefix] = max(out.get(prefix, 0), number + 1)
        return out


def _instant(now: datetime, minutes: int) -> str:
    moment = now.astimezone(UTC).replace(second=0, microsecond=0) + timedelta(minutes=minutes)
    return moment.strftime("%Y-%m-%dT%H:%M:00Z")


def _sample_key(field: Mapping, variant: str) -> str | None:
    return (field.get("sample_for") or {}).get(variant) or field.get("sample")


def _default(field: Mapping, variant: str, env: Environment, settings: Mapping, now: datetime,
             ids: _Ids) -> tuple[Any, str]:
    """(value, where it comes from) of a field the user gave no value for."""
    if key := _sample_key(field, variant):
        return env.samples.get(key, ""), "sample"
    if name := field.get("setting"):
        return settings.get(name, ""), "setting"
    if spec := field.get("new_id"):
        return ids.for_field(spec), "counter"
    if field.get("now") is not None:
        return _instant(now, field["now"]), "now"
    if field.get("ask"):
        return "", "ask"
    return static_default(field, variant), "default"


def _env_context(env: Environment) -> dict:
    return {"name": env.name, "stack": env.stack, "environment": env.environment,
            "production": env.production, "data": dict(env.data), "samples": dict(env.samples)}


def _cleared(kind: str, value: Any) -> bool:
    """Whether a caller-given value deliberately clears a field or cell."""
    if is_empty(value):
        return True
    if kind == "list" and isinstance(value, (str, list)):
        return coerce("list", value) is None
    return False


def _has_clears(fields: list[Mapping], given: Mapping) -> bool:
    for field in fields:
        name = field["id"]
        if name not in given:
            continue
        raw = given[name]
        if field["kind"] == "table":
            if raw in (None, "", []):
                return True
            if isinstance(raw, list):
                columns = {c["id"]: c["kind"] for c in field["columns"]}
                if any(isinstance(row, Mapping) and k in columns and _cleared(columns[k], v)
                       for row in raw for k, v in row.items()):
                    return True
        elif _cleared(field["kind"], raw):
            return True
    return False


def _rows(field: Mapping, given: Any, scope: Mapping, now: datetime, ids: _Ids,
          errors: list[ExpressionError] | None = None) -> list[dict]:
    from_caller = given is not _MISSING
    rows = ([] if given in (None, "") else given) if from_caller else (field.get("rows") or [])
    if not isinstance(rows, list) or not all(isinstance(row, Mapping) for row in rows):
        raise RecipeError(f"{field['id']} is a list of rows, each a mapping of column to value")
    known = {column["id"] for column in field["columns"]}
    out: list[dict] = []
    for position, row in enumerate(rows):
        if unknown := set(row) - known:
            raise RecipeError(f"{field['id']}: no such column: {', '.join(sorted(map(str, unknown)))}. "
                              f"The columns are {', '.join(c['id'] for c in field['columns'])}")
        cells: dict[str, Any] = {}
        for column in field["columns"]:
            name = column["id"]
            if from_caller and name in row:
                # Store a cleared cell as "" so later column expressions join it as "" instead of
                # "None", cleared booleans stay empty, and missing-column checks distinguish it from None.
                cells[name] = "" if _cleared(column["kind"], row[name]) else coerce(column["kind"], row[name])
                continue
            value: Any
            try:
                if not is_empty(row.get(name)):
                    value = row[name]
                elif column.get("new_id") and (not column.get("new_id_when")
                                               or evaluate(column["new_id_when"], dict(scope, row=cells))):
                    value = ids.for_row(column["new_id"])
                elif column.get("default_expr"):
                    value = evaluate(column["default_expr"],
                                     dict(scope, row=cells, rows=out, row_number=position + 1))
                elif column.get("now") is not None:
                    value = _instant(now, column["now"])
                else:
                    value = column.get("default")
            except ExpressionError as error:
                if errors is None:
                    raise
                errors.append(error)
                value = None
            cells[name] = coerce(column["kind"], value)
        out.append(cells)
    return out


def _typed(field: Mapping, value: Any) -> Any:
    """A value as an expression reads it. An empty one stays as it is, so that it joins to text as ""."""
    return value if field["kind"] == "table" or is_empty(value) else coerce(field["kind"], value)


@dataclass
class _Values:
    values: dict[str, Any]
    sources: dict[str, str]
    ids: _Ids


def _values(recipe: Mapping, variant: str, env: Environment, given: Mapping, settings: Mapping,
            counters: Mapping, now: datetime, extra: Mapping,
            errors: list[ExpressionError] | None = None) -> _Values:
    fixed = variant_of(recipe, variant).get("values") or {}
    fields = fields_of(recipe, variant)
    known = [field["id"] for field in fields if field["id"] not in fixed]
    if unknown := [name for name in given if name not in known]:
        raise RecipeError(f"this variant takes no value for {', '.join(unknown)}. It takes {', '.join(known)}")
    ids = _Ids(counters)
    values: dict[str, Any] = {}
    sources: dict[str, str] = {}
    # Table rows take their ids first, so that a single new id of the same prefix follows them.
    for field in sorted(fields, key=lambda f: f["kind"] != "table"):
        name = field["id"]
        if name in fixed:
            sources[name] = "fixed"
        elif field["kind"] == "table":
            # A column may read the tables before its own.
            values[name] = _rows(field, given.get(name, _MISSING), dict(extra, **values), now, ids, errors)
            sources[name] = "given" if name in given else "default"
        elif name in given:
            # Normalize cleared null/[] to "" so default_expr on other fields reads cleared values alike.
            values[name] = "" if _cleared(field["kind"], given[name]) else given[name]
            sources[name] = "given"
        else:
            values[name], sources[name] = _default(field, variant, env, settings, now, ids)
    # A computed default reads the other values, given ones included.
    for field in fields:
        name = field["id"]
        if field.get("default_expr") and name not in given and name not in fixed:
            scope = {**extra, **{f["id"]: _typed(f, values.get(f["id"])) for f in fields}, **fixed}
            try:
                values[name] = evaluate(field["default_expr"],
                                        dict(scope, default=_typed(field, values.get(name))))
            except ExpressionError as error:
                if errors is None:
                    raise
                errors.append(error)
    return _Values(values, sources, ids)


def _probes(field: Mapping, value: Any) -> list[Any]:
    """Other values of a field, to learn whether the field reaches a request."""
    kind = field["kind"]
    if kind == "select":
        return [option["value"] for option in field.get("options") or [] if str(option["value"]) != str(value)]
    if kind == "boolean":
        return [True, False] if is_empty(value) else [not value]
    if kind == "number":
        return [3]
    if kind == "list":
        return [["ZZPROBE1", "ZZPROBE2"]]
    if kind == "date":
        return ["2031-02-03"]
    return ["ZZPROBE"]


def _shape(chain: list[Request]) -> str:
    return json.dumps([[r.step["id"], r.body, r.query] for r in chain], sort_keys=True, default=str)


def _if_exprs(node: Any) -> list[str]:
    if isinstance(node, dict):
        out = [node["$if"]] if isinstance(node.get("$if"), str) else []
        for value in node.values():
            out.extend(_if_exprs(value))
        return out
    if isinstance(node, list):
        return [expr for item in node for expr in _if_exprs(item)]
    return []


def _field_used(recipe: Mapping, variant: str, name: str, steps: Mapping[str, bool]) -> bool:
    """Whether an enabled step of the variant reads `name` directly or through a derived value."""
    token = re.compile(rf"\b{re.escape(name)}\b")
    derived_uses = {
        derived_name for derived_name, rule in (recipe.get("derived") or {}).items()
        if any(ref.split(".")[0] == name for ref, _ in refs(rule))
        or (isinstance(rule, dict) and (
            rule.get("count") == name
            or name in (rule.get("first") or ())
            or rule.get("text") == name
            or (isinstance(rule.get("expr"), str) and token.search(rule["expr"]) is not None)
        ))
    }
    names = {name} | derived_uses
    name_tokens = [re.compile(rf"\b{re.escape(item)}\b") for item in names]
    for step in steps_of(recipe, variant, steps):
        if step.get("each") == name:
            return True
        if any(ref.split(".")[0] in names
               for part in (step.get("body"), step.get("query"))
               for ref, _ in refs(part)):
            return True
        if any(attr.get("when") in names
               or (isinstance(attr.get("value"), str)
                   and any(ref.split(".")[0] in names for ref, _ in refs(attr["value"])))
               for attr in step.get("attributes") or [] if applies(attr, variant)):
            return True
        step_exprs = [*([] if not isinstance(step.get("when"), str) else [step["when"]]),
                      *_if_exprs(step.get("body")),
                      *(rule["expr"] for rule in (step.get("derived") or {}).values()
                        if isinstance(rule, dict) and isinstance(rule.get("expr"), str))]
        if any(t.search(expr) for expr in step_exprs for t in name_tokens):
            return True
    return False


def _reaches(recipe: Mapping, variant: str, field: Mapping, values: Mapping, steps: Mapping,
             extra: Mapping, before: str, request_error: ExpressionError | None = None) -> bool:
    if field["kind"] == "table":
        return _field_used(recipe, variant, field["id"], steps)
    for probe in _probes(field, values.get(field["id"])):
        try:
            _, chain = requests(recipe, variant, dict(values, **{field["id"]: probe}), steps, extra)
        except RecipeError as error:
            if request_error is None or str(error) != str(request_error):
                return True
            continue
        if request_error is not None or _shape(chain) != before:
            return True
    return request_error is not None and _field_used(recipe, variant, field["id"], steps)


def _resolve(node: Any, variables: Mapping[str, str]) -> Any:
    if isinstance(node, str):
        return VARIABLE.sub(lambda m: variables.get(m[1], m[0]), node)
    if isinstance(node, dict):
        return {key: _resolve(value, variables) for key, value in node.items()}
    if isinstance(node, list):
        return [_resolve(value, variables) for value in node]
    return node


def _encoded(text: str) -> str:
    return "".join(part if part.startswith("{{") else quote(part, safe="-_.!~*'()")
                   for part in re.split(r"(\{\{[A-Za-z0-9_]+\}\})", text))


def _address(folder: Folder, path: str, query: Mapping | None) -> str:
    environments = folder.environments
    found = re.match(r"^/([A-Za-z0-9_-]+)(/.*)$", path)
    if found and found[1] in environments.components:
        base, rest = environments.components[found[1]], found[2]
    else:
        base, rest = environments.base, path
    url = "{{" + base + "}}" + re.sub(r"(?<!\{)\{([A-Za-z0-9_]+)\}(?!\})", r"{{\1}}", rest)
    if query:
        url += "?" + "&".join(f"{_encoded(str(k))}={_encoded(as_text(v))}" for k, v in query.items())
    return url


def request_name(folder: Folder, step: Mapping) -> dict | None:
    operation = step["operation"]
    rows = [row for row in folder.operations
            if row["method"] == operation["method"] and row["path"] == operation["path"]]
    if wanted := step.get("request"):
        rows = [row for row in rows if row["name"] == wanted]
    if len(rows) != 1:
        return None
    where = rows[0].get("folder") or []
    return {"collection": folder.collection,
            "folder": [where] if isinstance(where, str) else list(where), "name": rows[0]["name"]}


def _unnamed(folder: Folder, step: Mapping) -> str:
    """Why no request of the collection is named for a step. A guessed name would be pasted into
    the wrong request, and the list can be older than the collection.
    """
    call = f"{step['operation']['method']} {step['operation']['path']}"
    if wanted := step.get("request"):
        return f'The list of collection requests has no "{wanted}" for {call}. Do not guess another name.'
    return f"The list of collection requests names no single request for {call}. Do not guess a name."


def _production_note(folder: Folder, env: Environment, operation: Mapping) -> dict | None:
    if not env.production:
        return None
    method = operation["method"]
    if method == "POST" and re.search(r"/(search|query)$", operation["path"]):
        return {"kind": "note", "text": folder.environments.note}
    return None if method == "GET" else {"kind": "warning", "text": folder.environments.warning}


def _placeholders(*nodes: Any) -> list[str]:
    return list(dict.fromkeys(VARIABLE.findall(json.dumps(nodes, default=str))))


def _chain_uses(chain: list[Request], addresses: list[str]) -> list[list[dict]]:
    """For each request, the variables it reads that an earlier request's answer or body gives."""
    given: dict[str, tuple[int, str, str]] = {}
    out = []
    for number, (request, url) in enumerate(zip(chain, addresses), 1):
        step = request.step
        out.append([{"name": name, "step": given[name][0], "from": given[name][1], "at": given[name][2]}
                    for name in _placeholders(request.body, url, step.get("headers")) if name in given])
        for name, path in (step.get("post_response_vars") or {}).items():
            given[name] = (number, "response", path)
        for name, path in (step.get("request_vars") or {}).items():
            given[name] = (number, "body", path)
    return out


def _proof(step: Mapping, body: Any, proof: Mapping | None) -> dict | None:
    """The level of a body as it is shown: a field the user added to it has no proof."""
    if body is None or proof is None:
        return None
    paths = list(leaf_paths(body))
    flags = [flag for flag in step.get("flags") or [] if any(under(p, flag.get("path", "")) for p in paths)]
    marked: list[dict] = []

    def mark(root: str, kind: str, text: str) -> bool:
        lines = any(under(norm(p), root) for p in paths)
        marked.append({"path": root, "kind": kind, "text": text, "sent": lines})
        return lines

    for entry in proof["unproven"]:
        guess = next((flag for flag in flags if flag.get("kind") == "guess"
                      and under(entry["path"], norm(flag["path"]))), None)
        if guess and entry["kind"] == "field" and entry.get("status") == "none":
            mark(entry["path"], "guess", guess["text"])
        elif mark(entry["path"], entry["kind"],
                  entry.get("text") or _FIELD_TEXT[entry.get("status", "absent")]) and entry["kind"] == "absent":
            # The proof says the body does not send the field, and this one does.
            marked[-1].update(kind="unaudited", text=_FIELD_TEXT["unaudited"])
    added = 0
    for path in dict.fromkeys(norm(p) for p in paths):
        if path and path not in proof["fields"] and not any(under(path, row["path"]) for row in marked):
            mark(path, "unaudited", _FIELD_TEXT["unaudited"])
            added += 1
    level = 3 if proof["level"] == 4 and added else proof["level"]
    open_points = [{"path": flag["path"], "text": flag["text"]} for flag in flags
                   if flag.get("kind") in ("open", "guess")
                   and not any(under(norm(flag["path"]), row["path"]) or under(row["path"], norm(flag["path"]))
                               for row in marked)]
    return {"level": level, "label": label(level, len(marked)), "unproven": marked, "open": open_points,
            "examples": proof["examples"]}


def _names(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _rule_checks(folder: Folder, recipe: Mapping, chain: list[Request], skipped: set[int],
                 ctx: Mapping, incomplete: bool, *, has_row_gaps: bool = False,
                 has_stops: bool = False) -> list[dict]:
    every = [{"step": number, "id": r.step["id"], "method": r.step["operation"]["method"],
              "path": r.step["operation"]["path"], "body": r.body} for number, r in enumerate(chain, 1)]
    out: list[dict] = []

    def loop(rule: Mapping, scope: dict, loops: list, number: int | None) -> None:
        try:
            if loops:
                for item in evaluate(loops[0]["in"], scope) or []:
                    loop(rule, dict(scope, **{loops[0]["as"]: item}), loops[1:], number)
            elif evaluate(rule["when"], scope):
                out.append({"kind": rule.get("level", "stop"), "text": fill(rule["text"], scope),
                            "step": number, "rule": rule.get("id")})
        except ExpressionError:
            if not has_stops:
                raise

    for rule in folder.rules:
        # A body with holes would be reported twice, so its rules wait for the missing values.
        if incomplete and not rule.get("always"):
            continue
        if rule.get("recipe") and recipe["id"] not in rule["recipe"]:
            continue
        loops = list(rule.get("for") or [])
        if not rule.get("operation") and not rule.get("step"):
            if has_row_gaps and not rule.get("always"):
                continue
            loop(rule, dict(ctx, requests=every), loops, None)
            continue
        for number, request in enumerate(chain, 1):
            operation = request.step["operation"]
            if number in skipped \
                    or (rule.get("operation") not in (None, f"{operation['method']} {operation['path']}")) \
                    or (rule.get("step") not in (None, request.step["id"])):
                continue
            scope = dict(request.scope, body=request.body, step=number, requests=every)
            loop(rule, scope, loops, number)
    return out


def secret_variables(env: Environment) -> set[str]:
    """The variables of an environment whose value only the API client holds."""
    return {row["key"] for row in env.values if row["type"] == "secret" or names_secret(row["key"])} | {"token"}


def check_variables(folder: Folder, env: Environment, variables: Mapping[str, str]) -> None:
    """A variable a person may set: one the environments know, whose value is no secret."""
    refuse_secrets(dict(variables), "variables")
    secret = secret_variables(env)
    for name in variables:
        if name not in folder.environments.names or name in secret:
            raise RecipeError(f"variables cannot set {name!r}")


def check_inputs(folder: Folder, env: Environment, *, values: Mapping[str, Any], settings: Mapping[str, str],
                 counters: Mapping[str, Any], variables: Mapping[str, str]) -> None:
    """Refuse what no build or export may take, whether or not a request reads it: a text that looks
    like a secret, a counter that is no number, and a variable a person may not set."""
    for name, typed in (("values", values), ("settings", settings), ("counters", counters)):
        refuse_secrets(dict(typed), name)
    for prefix, value in counters.items():
        _counter(value, prefix)
    check_variables(folder, env, variables)


def build(folder: Folder, recipe_id: str, variant: str, environment: str = "", *,
          values: Mapping[str, Any] | None = None, counters: Mapping[str, Any] | None = None,
          settings: Mapping[str, str] | None = None, steps: Mapping[str, bool] | None = None,
          variables: Mapping[str, str] | None = None, view: str = "variables",
          now: datetime | None = None) -> dict:
    """The requests of a variant in order, with their bodies as the exact text to paste.

    Every body is withheld while any `stop` check holds: a chain is sent as a whole, and a person
    who can copy some of it sends half of it.
    """
    given, settings, steps = dict(values or {}), dict(settings or {}), dict(steps or {})
    variables = dict(variables or {})
    if view not in VIEWS:
        raise RecipeError(f"view is one of {', '.join(VIEWS)}")
    environments = folder.environments
    env = environments.get(environment or environments.default)
    recipe = folder.recipe(recipe_id)
    picked = variant_of(recipe, variant)
    optional = {s["id"] for s in recipe["steps"] if s.get("optional") and applies(s, variant)}
    if unknown := set(steps) - optional:
        raise RecipeError(f"no optional step {', '.join(sorted(unknown))}. "
                          f"The optional steps are {', '.join(sorted(optional)) or 'none'}")
    secret_names = secret_variables(env)
    check_inputs(folder, env, values=given, settings=settings, counters=counters or {}, variables=variables)
    filled = env.resolved(variables)
    extra = {"env": _env_context(env), "lookup": folder.lookup, "settings": settings}
    now = now or datetime.now(UTC)

    fields = fields_of(recipe, variant)
    # Defer expression failures only when the caller cleared a value, so a cleared required field
    # reports its stop instead of a type error while broken recipes still raise.
    errors: list[ExpressionError] | None = [] if _has_clears(fields, given) else None
    held = _values(recipe, variant, env, given, settings, counters or {}, now, extra, errors)
    # Coerce uncleared booleans before rendering so omitted booleans keep False/True while cleared
    # ones pass through as "" and stay empty.
    render_values = {
        field["id"]: (coerce("boolean", held.values[field["id"]])
                      if field["kind"] == "boolean" and held.sources[field["id"]] != "given"
                      else held.values[field["id"]])
        for field in fields if field["id"] in held.values
    }
    request_error: ExpressionError | None = None
    try:
        ctx, chain = requests(recipe, variant, render_values, steps, extra)
    except ExpressionError as error:
        if errors is None:
            raise
        errors.append(error)
        request_error = error
        ctx, chain = form_context(recipe, variant, render_values, extra), []

    # Missing values: only a field that reaches a request can stop it.
    before = _shape(chain)
    missing = [field for field in fields
               if field.get("required")
               and held.sources[field["id"]] != "fixed"
               and (held.sources[field["id"]] == "given" and not held.values[field["id"]]
                    if field["kind"] == "table" else is_empty(ctx[field["id"]]))
               and _reaches(recipe, variant, field, render_values, steps, extra, before, request_error)]
    checks: list[dict] = []

    def add(kind: str, text: str, step: int | None = None, **more: Any) -> None:
        checks.append({"kind": kind, "text": text, "step": step, **more})

    for field in [f for f in missing if f.get("setting") and held.sources[f["id"]] != "given"]:
        add("stop", f"Give the setting {field['setting']} ({field['label']}) for {env.label}. "
                    f"Each environment has its own value.", field=field["id"])
    unnumbered: dict[str, list[str]] = {}
    for field in missing:
        if held.sources[field["id"]] == "counter":
            unnumbered.setdefault(field["new_id"]["prefix"], []).append(f"{field['label']} ({field['id']})")
    for prefix, labels in unnumbered.items():
        add("stop", f"Give the counter {prefix} for {env.label}, the next free number, "
                    f"or a value for: {', '.join(labels)}.", counter=prefix)
    rest = [f for f in missing if held.sources[f["id"]] not in ("setting", "counter")]
    if rest:
        add("stop", "Give a value for: " + ", ".join(f"{f['label']} ({f['id']})" for f in rest) + ".")

    # Rows of a table: a request of an incomplete row is not complete.
    incomplete_rows: set[int] = set()
    has_row_gaps = False
    for field in fields:
        if field["kind"] != "table":
            continue
        for position, row in enumerate(held.values[field["id"]], 1):
            gaps = []
            for column in field["columns"]:
                if not is_empty(row.get(column["id"])):
                    continue
                needed = bool(column.get("required"))
                if not needed and column.get("required_when"):
                    try:
                        needed = bool(evaluate(column["required_when"], dict(extra, row=row)))
                    except ExpressionError as error:
                        if errors is None:
                            raise
                        errors.append(error)
                if needed:
                    hint = (f" or the counter {column['new_id']['prefix']}"
                            if column.get("new_id") and row.get(column["id"]) != "" else "")
                    gaps.append(f"{column['label']} ({column['id']}){hint}")
            if not gaps:
                continue
            has_row_gaps = True
            numbers = [n for n, r in enumerate(chain, 1)
                       if r.step.get("each") == field["id"]
                       and r.scope[r.step.get("as", "row")]["row_number"] == position]
            if not numbers:
                # A body that repeats over the table holds this row.
                numbers = [n for n, r in enumerate(chain, 1)
                           if any(name == field["id"] for name, _ in refs(r.step.get("body")))]
            incomplete_rows.update(numbers)
            add("stop", f"{field['label']}, row {position}: give {', '.join(gaps)}.",
                numbers[0] if numbers else None)

    required_stops = any(c["kind"] == "stop" for c in checks)
    if errors and not required_stops:
        raise errors[0]
    cleared_stops = errors is not None and required_stops

    checks.extend(_rule_checks(folder, recipe, chain, incomplete_rows, ctx, bool(missing),
                               has_row_gaps=has_row_gaps and cleared_stops, has_stops=cleared_stops))

    addresses = [_address(folder, r.step["operation"]["path"], r.query) for r in chain]
    uses = _chain_uses(chain, addresses)
    proofs = folder.proof(recipe_id, variant)
    number_of = {r.step["id"]: n for n, r in enumerate(chain, 1)}
    out = []
    for number, (request, url, used) in enumerate(zip(chain, addresses, uses), 1):
        step = request.step
        operation = step["operation"]
        headers = dict(environments.headers) | dict(step.get("headers") or {})
        if request.body is None:
            headers.pop("Content-Type", None)
        at = f"Step {number}: " if len(chain) > 1 else ""
        # A value that only an earlier answer holds, typed by hand into this body.
        for field in recipe["form"]:
            source = number_of.get(field.get("from_step"))
            if source and source < number:
                path = next((p for name, p in refs(step.get("body")) if name == field["id"]), None)
                if path is not None:
                    add("check", f"Step {number}: replace {path} with the {field['label'].lower()} "
                                 f"from the response of step {source}.", number)
        for name in _placeholders(request.body, url, headers):
            if name in environments.names and name in secret_names:
                continue
            if name in filled or any(use["name"] == name for use in used):
                continue
            add("check", f"{at}No environment value fills {{{{{name}}}}} on {env.label}. "
                         f"Set it in the API client before you send.", number)
        proof = _proof(step, request.body, proofs.get(step["id"]))
        named = request_name(folder, step)
        if named is None and folder.operations:
            add("check", _unnamed(folder, step), number)
        if proof:
            for row in proof["unproven"]:
                if row["kind"] == "deviation" and row["sent"]:
                    add("check", f"{at}Check {row['path'].rsplit('.', 1)[-1]}. {row['text']}", number)
            weak = list(dict.fromkeys(row["path"].rsplit(".", 1)[-1] for row in proof["unproven"]
                                      if row["kind"] != "deviation" and row["sent"]))
            if proof["level"] >= 3 and weak:
                add("check", f"{at}No real payload proves {_names(weak)}. "
                             f"Check {'it' if len(weak) == 1 else 'them'} in your tenant.", number)
            if proof["level"] < 3:
                add("check", f"{at}No real payload proves this body. Send it to a test tenant first "
                             f"and read the response.", number)
        for use in used:
            add("check", f"Step {number} uses {{{{{use['name']}}}}}. After you send step {use['step']}, "
                         f"set it to {use['at']} of its {use['from']}.", number)
        shown = filled if view == "values" else {}
        out.append({
            "step": number, "id": step["id"], "title": step["title"],
            "why": " ".join(str(step.get("why") or "").split()),
            "request": named,
            "method": operation["method"], "url": _resolve(url, shown),
            "headers": _resolve(headers, shown),
            "body": None if request.body is None else
            json.dumps(_resolve(request.body, shown), indent=2, ensure_ascii=False),
            "production": _production_note(folder, env, operation),
            "proof": proof, "uses": used,
        })

    if view == "values":
        add("note", f"The requests hold the values of {env.name}. Send them to {env.label} only.")
    else:
        add("note", f"The requests use variables. In the API client, select the environment {env.name}.")
    unique = {(c["kind"], c["text"]): c for c in checks}
    checks = sorted(unique.values(), key=lambda c: _RANK[c["kind"]])

    stops = [c for c in checks if c["kind"] == "stop"]
    if stops:
        for entry in out:
            entry["body"] = None
    return {
        "recipe": recipe_id, "variant": picked["id"], "title": f"{recipe['title']}: {picked['title']}",
        "environment": env.name, "production": env.production, "view": view,
        "blocked": bool(stops), "checks": checks, "requests": out,
        "values": {name: ctx[name] for name in held.values},
        "next_counters": {} if stops else held.ids.following(json.dumps([[r["url"], r["body"]] for r in out])),
    }


def describe(folder: Folder, recipe_id: str, variant: str, environment: str = "", *,
             now: datetime | None = None) -> dict:
    """The fields a variant takes on an environment, with the value each has when none is given."""
    environments = folder.environments
    env = environments.get(environment or environments.default)
    recipe = folder.recipe(recipe_id)
    picked = variant_of(recipe, variant)
    fixed = picked.get("values") or {}
    extra = {"env": _env_context(env), "lookup": folder.lookup, "settings": {}}
    held = _values(recipe, variant, env, {}, {}, {}, now or datetime.now(UTC), extra)

    def shown(entry: Mapping) -> dict:
        out = {"id": entry["id"], "label": entry["label"], "kind": entry["kind"],
               "required": bool(entry.get("required"))}
        if entry.get("help"):
            out["help"] = " ".join(str(entry["help"]).split())
        if entry.get("options"):
            out["options"] = [{"value": option["value"], "label": option.get("label", str(option["value"]))}
                              for option in entry["options"]]
        return out

    fields = []
    for entry in fields_of(recipe, variant):
        name = entry["id"]
        if name in fixed:
            continue
        out = shown(entry)
        source = held.sources[name]
        if source == "counter":
            out["counter"] = entry["new_id"]["prefix"]
        elif source == "setting":
            out["setting"] = entry["setting"]
        elif entry["kind"] == "table":
            out["columns"] = [
                shown(column) | ({"counter": column["new_id"]["prefix"]} if column.get("new_id") else {})
                for column in entry["columns"]]
            out["default"] = held.values[name]
        else:
            out["default"] = held.values[name]
        if source == "sample" and is_empty(out.get("default")):
            source = "ask"
        out["from"] = _FROM[source if source != "given" else "default"]
        fields.append(out)
    return {
        "recipe": recipe_id, "variant": variant, "title": f"{recipe['title']}: {picked['title']}",
        "summary": picked.get("summary") or recipe.get("summary") or "",
        "environment": env.name, "production": env.production,
        "fields": fields,
        "optional_steps": [{"id": s["id"], "label": s["optional"].get("label", s["title"]),
                            "on": s["optional"].get("default", True)}
                           for s in recipe["steps"] if s.get("optional") and applies(s, variant)],
        "steps": [{"id": s["id"], "title": s["title"], "method": s["operation"]["method"],
                   "path": s["operation"]["path"]} for s in steps_of(recipe, variant)],
    }
