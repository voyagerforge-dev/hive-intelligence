"""What proves a request body: the test examples of a recipe folder compared with what it renders.

An example (`examples/*.yaml`) holds one payload that worked, or one from documentation, with the
field values that make the recipe build the same request. Each body then has a level:

4  a payload that worked proves every field
3  a payload that worked proves the body, except the fields listed
2  each field names its row in the project's mapping (`sources`)
1  documentation gives each field (`docs` or a documented example)
0  some field has no proof
"""
from __future__ import annotations

import copy
import re
from collections.abc import Mapping, Sequence
from typing import Any

from hive.recipes import RecipeError
from hive.recipes.render import Request, requests
from hive.recipes.template import leaf_paths

ABSENT = "absent"
MATCHES = ("exact", "subset", "shape", "mapped")
EVIDENCE = ("payload", "documented")
KINDS = {"documentation": "a documented example", "template": "a project file",
         "other-project": "a real request of another project", "internal-test": "an internal test"}
KEYS = {"title", "source", "recipe", "variant", "step", "form", "payload", "wrapper", "index",
        "body_wrapper", "body_index", "evidence", "kind", "truncated", "match", "require", "same",
        "extra", "loose", "map", "deviations", "covers", "edits"}
STATUS_LEVEL = {"sheet": 2, "documented": 1, "none": 0}
# A setting has no stored value; a sample in its place lets its fields be checked.
SETTING_SAMPLE = "SETTING-SAMPLE"
INDEX = re.compile(r"\[\d+\]")
_SEGMENT = re.compile(r"([^.\[\]]*)(?:\[(\d+)\])?")
_VARIABLE = re.compile(r"\{\{[A-Za-z_][A-Za-z0-9_]*\}\}")
_MISSING = object()

Key = tuple[str, str, str]


def norm(path: str) -> str:
    """A path without list indexes: `Lines[0].Id` becomes `Lines[].Id`."""
    return INDEX.sub("[]", path)


def under(path: str, root: str) -> bool:
    return path == root or path.startswith((root + ".", root + "["))


def _segments(path: str):
    for segment in path.split("."):
        found = _SEGMENT.fullmatch(segment)
        if not found or (not found[1] and found[2] is None):
            raise RecipeError(f"bad path {path!r}")
        yield found[1], None if found[2] is None else int(found[2])


def get_path(node: Any, path: str) -> Any:
    for key, index in _segments(path):
        if key:
            if not isinstance(node, dict) or key not in node:
                return _MISSING
            node = node[key]
        if index is not None:
            if not isinstance(node, list) or index >= len(node):
                return _MISSING
            node = node[index]
    return node


def _put(root: Any, path: str, value: Any) -> None:
    """Set the value at a path, or delete it for _MISSING. The parents must exist."""
    steps = [step for key, index in _segments(path) for step in (key or None, index) if step is not None]
    node = root
    for step in steps[:-1]:
        node = node[step]
    last = steps[-1]
    if value is not _MISSING:
        node[last] = value
    elif isinstance(node, dict):
        node.pop(last, None)
    elif last < len(node):
        del node[last]


def same_type(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool)
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return True
    return type(a) is type(b)


def _differs(ours: Any, theirs: Any) -> bool:
    return ours is _MISSING or theirs is _MISSING or not same_type(ours, theirs) or ours != theirs


def _shown(value: Any) -> str:
    return "nothing" if value is _MISSING else repr(value)


def _diff(ours: Any, theirs: Any, path: str = ""):
    if isinstance(ours, dict) and isinstance(theirs, dict):
        for key in sorted(set(ours) | set(theirs)):
            inner = f"{path}.{key}" if path else key
            if key in ours and key in theirs:
                yield from _diff(ours[key], theirs[key], inner)
            else:
                yield inner, ours.get(key, _MISSING), theirs.get(key, _MISSING)
    elif isinstance(ours, list) and isinstance(theirs, list):
        for position in range(max(len(ours), len(theirs))):
            inner = f"{path}[{position}]"
            if position < len(ours) and position < len(theirs):
                yield from _diff(ours[position], theirs[position], inner)
            else:
                yield (inner, ours[position] if position < len(ours) else _MISSING,
                       theirs[position] if position < len(theirs) else _MISSING)
    elif _differs(ours, theirs):
        yield path, ours, theirs


def _payload(example: Mapping) -> Any:
    payload = example["payload"]
    if example.get("wrapper"):
        payload = payload[example["wrapper"]][example.get("index", 0)]
    return copy.deepcopy(payload)


def _compared_part(example: Mapping, body: Any) -> Any:
    wrapper, index = example.get("body_wrapper"), example.get("body_index")
    if wrapper:
        index = index or 0
        if not isinstance(body, dict) or not isinstance(body.get(wrapper), list) or index >= len(body[wrapper]):
            raise RecipeError(f"body_wrapper {wrapper}: the body has no list under it with an item {index}")
        return body[wrapper][index]
    if index is None:
        return body
    if not isinstance(body, list) or index >= len(body):
        raise RecipeError(f"body_index {index}: the body is not a list with that item")
    return body[index]


def _prefix(example: Mapping) -> str:
    """What turns a path of the compared record into a path of the whole body."""
    if example.get("body_wrapper"):
        return f"{example['body_wrapper']}[]."
    return "[]." if example.get("body_index") is not None else ""


def render_body(recipe: Mapping, variant: str, step: str, form: Mapping[str, Any]) -> Any:
    _, chain = requests(recipe, variant, form, {step: True})
    for request in chain:
        if request.step["id"] == step:
            return request.body
    raise RecipeError(f"recipe {recipe['id']}, variant {variant}: no step {step}")


def _leaf_set(node: Any) -> set[str]:
    return {norm(path) for path in leaf_paths(node)}


def _listed(example: Mapping, key: str, problems: list[str]) -> set[str]:
    out = set()
    for entry in example.get(key) or []:
        if not isinstance(entry, dict) or not entry.get("path") or not entry.get("why"):
            problems.append(f"{key} needs a path and why")
        else:
            out.add(norm(entry["path"]))
    return out


def _expected(example: Mapping, payload: Any, problems: list[str]) -> Any:
    """The payload with the listed deviations applied: what the body must be."""
    expected = copy.deepcopy(payload)
    for entry in example.get("deviations") or []:
        if not isinstance(entry, dict) or not {"path", "theirs", "ours", "why"} <= set(entry):
            problems.append("a deviation needs path, theirs, ours and why")
            continue
        theirs = _MISSING if entry["theirs"] == ABSENT else entry["theirs"]
        have = get_path(payload, entry["path"])
        if have is not theirs and _differs(have, theirs):
            problems.append(f"deviation {entry['path']}: the payload holds {_shown(have)}, not {_shown(theirs)}")
            continue
        _put(expected, entry["path"], _MISSING if entry["ours"] == ABSENT else entry["ours"])
    return expected


def _compare(example: Mapping, ours: Any, payload: Any) -> list[str]:
    match = example.get("match", "exact")
    problems: list[str] = []
    if match == "exact":
        expected = _expected(example, payload, problems)
        problems += [f"{path}: the body sends {_shown(a)}, the payload holds {_shown(b)}"
                     for path, a, b in _diff(ours, expected)]
        return problems
    if match == "mapped":
        if not example.get("map"):
            return ["a mapped example needs map"]
        for body_path, payload_path in example["map"].items():
            a, b = get_path(ours, body_path), get_path(payload, payload_path)
            if _differs(a, b):
                problems.append(f"{body_path}: the body sends {_shown(a)}, the payload holds {_shown(b)}")
        return problems
    theirs_keys, ours_keys = _leaf_set(payload), _leaf_set(ours)
    extra = _listed(example, "extra", problems)
    if not example.get("truncated"):
        problems += [f"{path}: the body sends it and the payload does not have it (list it under extra)"
                     for path in sorted(ours_keys - theirs_keys)
                     if not any(under(path, root) for root in extra)]
    problems += [f"extra {root}: the body does not send it" for root in sorted(extra)
                 if not any(under(path, root) for path in ours_keys)]
    problems += [f"{path}: the payload has it and the body does not"
                 for path in example.get("require") or [] if get_path(ours, path) is _MISSING]
    for path in example.get("same") or []:
        a, b = get_path(ours, path), get_path(payload, path)
        if _differs(a, b):
            problems.append(f"{path}: the body sends {_shown(a)}, the payload holds {_shown(b)}")
    if match == "shape":
        loose = _listed(example, "loose", problems)
        for path in sorted(leaf_paths(ours)):
            a, b = get_path(ours, path), get_path(payload, path)
            if b is not _MISSING and norm(path) not in loose and not same_type(a, b):
                problems.append(f"{path}: the body sends {type(a).__name__}, the example holds "
                                f"{type(b).__name__} (list it under loose)")
        problems += [f"loose {path}: the body does not send it" for path in sorted(loose - ours_keys)]
    return problems


def _invalid(example: Mapping) -> str | None:
    if missing := {"title", "source", "recipe", "variant", "step", "payload"} - set(example):
        return f"missing {', '.join(sorted(missing))}"
    if unknown := set(example) - KEYS:
        return f"unknown keys: {', '.join(sorted(unknown))}"
    match, evidence = example.get("match", "exact"), example.get("evidence", "payload")
    if match not in MATCHES or evidence not in EVIDENCE:
        return f"match is one of {', '.join(MATCHES)} and evidence one of {', '.join(EVIDENCE)}"
    if example.get("kind") is not None and (evidence != "documented" or example["kind"] not in KINDS):
        return f"kind is for documented evidence and is one of {', '.join(KINDS)}"
    if example.get("truncated") and (example.get("extra") or match not in ("subset", "shape")):
        return "a truncated example is a subset or shape match without extra"
    return None


def check_example(example: Mapping, recipes: Mapping[str, Mapping]) -> list[str]:
    """What is wrong with one example against the recipes: nothing when body and payload agree."""
    if problem := _invalid(example):
        return [problem]
    match = example.get("match", "exact")

    def body_for(recipe_id: str, variant: str, step: str, form: Mapping) -> Any:
        if recipe_id not in recipes:
            raise RecipeError(f"no recipe {recipe_id}")
        return _compared_part(example, render_body(recipes[recipe_id], variant, step, form))

    try:
        payload = _payload(example)
        ours = body_for(example["recipe"], example["variant"], example["step"], example.get("form") or {})
        problems = _compare(example, ours, payload)
        for cover in example.get("covers") or []:
            recipe_id = cover.get("recipe", example["recipe"])
            for variant in cover.get("variants") or []:
                head = f"covers {recipe_id}/{variant}: "
                body = body_for(recipe_id, variant, cover.get("step", example["step"]),
                                cover.get("form") or example.get("form") or {})
                if match == "exact":
                    varies = cover.get("varies") or []
                    expected = _expected(example, payload, [])
                    for tree in (body, expected):
                        for path in varies:
                            if get_path(tree, path) is not _MISSING:
                                _put(tree, path, _MISSING)
                    problems += [f"{head}{path}: the body sends {_shown(a)}, the payload holds {_shown(b)}"
                                 for path, a, b in _diff(body, expected)]
                elif match == "mapped":
                    without = {norm(path) for path in cover.get("without") or []}
                    for body_path, payload_path in (example.get("map") or {}).items():
                        a, b = get_path(body, body_path), get_path(payload, payload_path)
                        if norm(body_path) in without:
                            if a is not _MISSING:
                                problems.append(f"{head}without {body_path}: the body sends it")
                        elif _differs(a, b):
                            problems.append(f"{head}{body_path}: the body sends {_shown(a)}, "
                                            f"the payload holds {_shown(b)}")
                else:
                    problems += [head + problem for problem in _compare(example, body, payload)]
        return problems
    except (RecipeError, KeyError, IndexError, TypeError, AttributeError) as error:
        return [f"{error}"]


def _deviations(example: Mapping) -> list[dict]:
    """The differences from the payload that a reader is told, as paths of the whole body.
    A value that is only a `{{variable}}` stands for the environment and is no difference."""
    def parent(path: str) -> str:
        return path.rsplit(".", 1)[0] if "." in path else ""

    rows = [dict(entry, path=_prefix(example) + norm(entry["path"]))
            for entry in example.get("deviations") or []
            if isinstance(entry, dict) and {"path", "theirs", "ours", "why"} <= set(entry)
            and not (isinstance(entry["ours"], str) and _VARIABLE.fullmatch(entry["ours"]))]
    out: list[dict] = []
    seen: set[str] = set()
    for row in rows:
        if row["path"] in seen:
            continue
        name = row["path"].rsplit(".", 1)[-1]
        if row["ours"] == ABSENT:
            # The same value under another name is one difference, at the name the body sends.
            twin = next((other for other in rows if other["theirs"] == ABSENT and other["ours"] == row["theirs"]
                         and parent(other["path"]) == parent(row["path"])), None)
            if twin:
                seen.update((row["path"], twin["path"]))
                out.append({"path": twin["path"], "sends": True,
                            "text": f"The real payload names this field {name}. {row['why']}"})
                continue
            text = f"The real payload has this field. The body does not send it. {row['why']}"
        elif row["theirs"] == ABSENT:
            if any(other["ours"] == ABSENT and other["theirs"] == row["ours"]
                   and parent(other["path"]) == parent(row["path"]) for other in rows):
                continue
            text = f"The real payload does not have this field. {row['why']}"
        elif isinstance(row["theirs"], (dict, list)):
            text = f"The real payload holds another value here. {row['why']}"
        else:
            text = f"The real payload holds {row['theirs']} here. {row['why']}"
        seen.add(row["path"])
        out.append({"path": row["path"], "sends": row["ours"] != ABSENT, "text": text})
    return out


def coverage(examples: Sequence[Mapping]) -> dict[Key, list[dict]]:
    """{(recipe, variant, step): what each example proves of that body}."""
    out: dict[Key, list[dict]] = {}
    for example in examples:
        evidence, match = example.get("evidence", "payload"), example.get("match", "exact")
        prefix = _prefix(example)
        proves = None
        if example.get("truncated"):
            try:
                proves = {prefix + path for path in _leaf_set(_payload(example))}
            except (KeyError, IndexError, TypeError):
                proves = set()
        varies: list[str] | None = []
        if match in ("subset", "shape"):
            varies = [prefix + norm(entry["path"]) for entry in example.get("extra") or []
                      if isinstance(entry, dict) and entry.get("path")]
        elif match == "mapped":
            varies = None
        base = {"title": example.get("title"), "match": match, "evidence": evidence,
                "kind": example.get("kind") or "documentation", "deviations": _deviations(example)}
        mapped = {prefix + norm(path) for path in example.get("map") or {}}
        key = (str(example.get("recipe")), str(example.get("variant")), str(example.get("step")))
        out.setdefault(key, []).append(dict(base, varies=varies, proves=proves,
                                            mapped=mapped if varies is None else None))
        for cover in example.get("covers") or []:
            if match == "exact":
                entry = dict(base, varies=[prefix + norm(path) for path in cover.get("varies") or []],
                             mapped=None, proves=None)
            elif match == "mapped":
                entry = dict(base, varies=None, proves=None,
                             mapped=mapped - {prefix + norm(path) for path in cover.get("without") or []})
            else:
                entry = dict(base, varies=varies, mapped=None, proves=proves)
            for variant in cover.get("variants") or []:
                other = (str(cover.get("recipe", example.get("recipe"))), str(variant),
                         str(cover.get("step", example.get("step"))))
                out.setdefault(other, []).append(entry)
    return out


def _covers(entry: Mapping, path: str) -> bool:
    path = norm(path)
    if entry["proves"] is not None:
        return path in entry["proves"]
    if entry["mapped"] is not None:
        return path in entry["mapped"]
    return not any(under(path, varying) for varying in entry["varies"])


def _source(sources: Mapping | None, path: str) -> bool:
    return any(under(norm(path), norm(name)) for name in sources or {})


def _status(step: Mapping, entries: Sequence[Mapping], path: str) -> str:
    if any(entry["evidence"] == "payload" and _covers(entry, path) for entry in entries):
        return "payload"
    if _source(step.get("sources"), path):
        return "sheet"
    if any(flag.get("kind") == "guess" and under(norm(path), norm(flag.get("path", "")))
           for flag in step.get("flags") or []):
        return "none"
    if _source(step.get("docs"), path) or any(
            entry["evidence"] == "documented" and _covers(entry, path) for entry in entries):
        return "documented"
    return "none"


def _unproven(status: str, fields: Sequence[tuple[str, str]], entries: Sequence[Mapping]) -> list[dict]:
    if status == "none":
        return [{"path": path, "kind": "field", "status": own} for path, own in fields if own == "none"]
    if status != "payload":
        return []
    out = [{"path": path, "kind": "field", "status": own} for path, own in fields if own != "payload"]
    seen: set[str] = {str(row["path"]) for row in out}
    payloads = [entry for entry in entries if entry["evidence"] == "payload"]
    for entry in payloads:
        for varying in entry["varies"] or []:
            if varying in seen or any(under(path, varying) for path, _ in fields):
                continue
            # A payload equal to the whole body proves that the field is not sent.
            if any(other is not entry and other["match"] == "exact"
                   and not any(under(varying, w) or under(w, varying) for w in other["varies"] or [])
                   for other in payloads):
                continue
            seen.add(varying)
            out.append({"path": varying, "kind": "absent"})
    for entry in payloads:
        for difference in entry["deviations"]:
            path = difference["path"]
            if path in seen or any(under(path, varying) for varying in entry["varies"] or []):
                continue
            if difference["sends"] and not any(under(own, path) for own, _ in fields):
                continue
            seen.add(path)
            out.append({"path": path, "kind": "deviation" if difference["sends"] else "absent",
                        "text": difference["text"]})
    return out


def label(level: int, unproven: int = 0) -> str:
    if level == 3:
        return f"Proven by a real payload, except {unproven} field{'' if unproven == 1 else 's'}"
    return {4: "Proven by a real payload", 2: "From the mapping, no real payload",
            1: "From documentation, no real payload", 0: "Not proven"}[level]


def prove(recipe: Mapping, variant: str, covered: Mapping[Key, Sequence[Mapping]]) -> dict[str, dict]:
    """{step id: proof} of the bodies of one variant, rendered with the defaults of the recipe and
    every optional step on, so that the level does not move with what a user types."""
    form = {field["id"]: SETTING_SAMPLE for field in recipe["form"] if field.get("setting")}
    every = {step["id"]: True for step in recipe["steps"] if step.get("optional")}
    try:
        _, chain = requests(recipe, variant, form, every)
    except RecipeError:
        return {}
    bodies: dict[str, list[Request]] = {}
    for request in chain:
        if request.body is not None:
            bodies.setdefault(request.step["id"], []).append(request)
    out = {}
    for step_id, rows in bodies.items():
        step = rows[0].step
        entries = covered.get((recipe["id"], variant, step_id)) or []
        fields: dict[str, str] = {}
        for request in rows:
            for path in leaf_paths(request.body):
                fields.setdefault(norm(path), _status(step, entries, path))
        if any(entry["evidence"] == "payload" for entry in entries):
            status = "payload"
        elif fields and set(fields.values()) <= {"sheet", "payload"}:
            status = "sheet"
        elif fields and set(fields.values()) <= {"documented", "sheet", "payload"}:
            status = "documented"
        else:
            status = "none"
        used = [entry for entry in entries if entry["evidence"] == status]
        unproven = _unproven(status, list(fields.items()), used)
        level = (3 if unproven else 4) if status == "payload" else STATUS_LEVEL[status]
        out[step_id] = {"level": level, "status": status, "unproven": unproven, "fields": set(fields),
                        "examples": list(dict.fromkeys(entry["title"] for entry in used))}
    return out
