"""`hive corpus pin`: the engine version a corpus pins, checked.

The `engine` dependency group of the corpus's pyproject.toml is the one place the version is
stated. The pin check speaks for what the repository commits; `--installed` also asks one
environment what it holds.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from hive.corpus.manifest import ROOT_HELP, corpus_root

ENGINE = "vf-hive"
# {distribution: the package it installs}
PACKAGES = {ENGINE: "hive", "vf-hive-prep": "hiveprep"}

# name[extras]==X.Y.Z and nothing else. No wildcard: `==0.12.0.*` is a PEP 440 prefix match that
# also accepts 0.12.0.post1. A corpus has no lockfile, so anything that resolves to more than one
# release leaves "which engine produced these cards" unanswerable.
EXACT_PIN = re.compile(r"([A-Za-z0-9._-]+)(?:\[[A-Za-z0-9._-]+(?:, *[A-Za-z0-9._-]+)*\])?"
                       r"==([0-9]+(?:\.[0-9]+)*)")

# The [tool.uv] keys reviewed and found to have no bearing on where a dependency resolves from.
UV_ALLOWED = {"package"}
# The [tool.uv] keys that hold requirement strings: the key may appear, and each entry is read.
UV_INSPECTED = {"override-dependencies", "constraint-dependencies",
                "build-constraint-dependencies"}
# Every other [tool.uv] key is refused: a permitted list can be kept up, a forbidden one cannot.

SOURCE_TOKENS = ("@", "git+", "http://", "https://", "file://", "ssh://")
REQUIREMENT_NAME = re.compile(r"\s*([A-Za-z0-9._-]+)")

# Runs inside the interpreter under test, which need not hold this package.
PROBE = r"""
import importlib.metadata as md
import importlib.util
import json
import os
import sysconfig

paths = sysconfig.get_paths()
report = {
    "site": sorted({os.path.realpath(paths[k]) for k in ("purelib", "platlib") if paths.get(k)}),
    "packages": {},
}
for dist, module in json.loads(os.environ["PROBE_PACKAGES"]).items():
    try:
        version = md.version(dist)
    except md.PackageNotFoundError:
        version = None
    try:
        spec = importlib.util.find_spec(module)
    except Exception:
        spec = None
    origin = getattr(spec, "origin", None)
    report["packages"][dist] = {"version": version,
                                "origin": os.path.realpath(origin) if origin else None}
print(json.dumps(report))
"""


def _normalised(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _table(parent: dict, key: str, problems: list[str]) -> dict:
    value = parent.get(key, {})
    if isinstance(value, dict):
        return value
    problems.append(f"[{key}] is not a table")
    return {}


def _uv_problems(uv: dict) -> list[str]:
    problems = []
    for key in sorted(uv):
        if key in UV_ALLOWED:
            continue
        if key not in UV_INSPECTED:
            problems.append(f"tool.uv.{key} is not a key this check recognises, and it may "
                            "redirect where the engine resolves from")
            continue
        value = uv[key]
        for item in value if isinstance(value, list) else [value]:
            text = item if isinstance(item, str) else repr(item)
            named = REQUIREMENT_NAME.match(text)
            if any(token in text for token in SOURCE_TOKENS):
                problems.append(f"tool.uv.{key} names a source, not a version: {text}")
            elif named and f"{_normalised(named[1])}-".startswith(f"{ENGINE}-"):
                problems.append(f"tool.uv.{key} names an engine package: {text}; the engine group "
                                "is the only place the engine version is stated")
    return problems


def read_pin(root: Path) -> tuple[dict[str, str], list[str], list[str]]:
    """{distribution: version}, the requirement lines, and why the pin is refused."""
    path = root / "pyproject.toml"
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        return {}, [], [f"{path} could not be read: {error}"]
    problems: list[str] = []
    if (root / "uv.toml").exists():
        problems.append("there is a uv.toml beside pyproject.toml, which uv reads in preference "
                        "to [tool.uv]; put uv settings in [tool.uv], where they are checked")
    project = _table(document, "project", problems)
    if project.get("dependencies") != []:
        problems.append("[project].dependencies must be present and empty: the engine group is "
                        "the whole dependency surface of a corpus")
    if "optional-dependencies" in project:
        problems.append("[project.optional-dependencies] is a second dependency surface")
    if "build-system" in document:
        problems.append("[build-system] resolves requirements of its own; a corpus builds nothing")
    groups = _table(document, "dependency-groups", problems)
    for name in sorted(set(groups) - {"engine"}):
        problems.append(f"unexpected dependency group {name}: only `engine` is checked")
    entries = groups.get("engine")
    if not isinstance(entries, list):
        problems.append("there is no `engine` dependency group, the one place the engine version "
                        "is stated")
        entries = []
    versions: dict[str, str] = {}
    accepted: list[str] = []
    for entry in entries:
        match = EXACT_PIN.fullmatch(entry) if isinstance(entry, str) else None
        if not match:
            problems.append(f"{entry!r} is not a plain exact pin (name==X.Y.Z, extras allowed)")
        elif match[1] not in PACKAGES:
            problems.append(f"unexpected package in the engine group: {entry}; it may name "
                            f"{' and '.join(PACKAGES)}")
        elif match[1] in versions:
            problems.append(f"{match[1]} is named twice in the engine group")
        else:
            versions[match[1]] = match[2]
            accepted.append(entry)
    if ENGINE not in versions:
        problems.append(f"the engine group does not name {ENGINE}")
    if len(set(versions.values())) > 1:
        problems.append("the engine group pins more than one version: "
                        + ", ".join(sorted(set(versions.values()))))
    problems += _uv_problems(_table(_table(document, "tool", problems), "uv", problems))
    return versions, accepted, problems


def installed_problems(python: str, versions: dict[str, str]) -> list[str]:
    """Why the environment of `python` is not the pin.

    The version and the place of the import are both needed: a source tree on PYTHONPATH gives the
    right metadata and the wrong code.
    """
    try:
        probe = subprocess.run(
            [python, "-c", PROBE], capture_output=True, text=True, check=False,
            env={**os.environ, "PROBE_PACKAGES":
                 json.dumps({dist: PACKAGES[dist] for dist in versions})})
    except OSError as error:
        return [f"{python} could not be run: {error}"]
    try:
        if probe.returncode != 0:
            raise ValueError(probe.stderr.strip())
        seen = json.loads(probe.stdout)
    except ValueError as error:
        return [f"{python} could not be asked what it has installed: {error}"]
    problems = []
    for dist, pinned in versions.items():
        found = seen["packages"][dist]
        version, origin, module = found["version"], found["origin"], PACKAGES[dist]
        if version is None:
            problems.append(f"{dist} is not installed in {python}; the pin names it at {pinned}")
        elif version != pinned:
            problems.append(f"{dist} is installed at {version}, and pyproject.toml pins {pinned}")
        if origin is None:
            if version is not None:
                problems.append(f"{dist} reports {version} but `import {module}` finds nothing")
        elif not any(origin.startswith(site + os.sep) for site in seen["site"]):
            problems.append(f"`import {module}` resolves to {origin}, outside that interpreter's "
                            "own site-packages (a source tree on PYTHONPATH?)")
    return problems


def report(problems: list[str]) -> int:
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    return int(bool(problems))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hive corpus pin",
        description="Check that a corpus pins one published Hive version and that nothing it "
                    "commits redirects where that version comes from.")
    parser.add_argument("--root", help=ROOT_HELP)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--requirements", action="store_true",
                      help="print the pinned requirement lines and nothing else")
    mode.add_argument("--installed", metavar="PYTHON",
                      help="also check that PYTHON's environment is the pin")
    args = parser.parse_args(argv)
    if args.installed is not None and not args.installed.strip():
        parser.error("--installed is empty")
    versions, requirements, problems = read_pin(corpus_root(args.root))
    if args.installed is not None and not problems:
        if shutil.which(args.installed):
            problems = installed_problems(args.installed, versions)
        else:
            problems = [f"--installed {args.installed} could not be run: there is no such program"]
    if problems:
        return report(problems)
    if args.requirements:
        print("\n".join(requirements))
    elif args.installed is not None:
        print(f"{args.installed} has the engine installed at {versions[ENGINE]}, from its own "
              "site-packages")
    else:
        print(f"pyproject.toml pins the engine at {versions[ENGINE]}, and nothing committed here "
              "redirects it")
    return 0
