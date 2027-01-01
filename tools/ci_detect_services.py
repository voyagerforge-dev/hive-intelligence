#!/usr/bin/env python3
"""Path-to-package classifier for the CI package matrix.

Single authority for which packages the CI matrix runs: the engine, named ``.`` because its
``pyproject.toml`` is at the repository root, and each package under ``tooling/``.
``.github/workflows/ci.yml`` invokes this script; tests import the same
functions. Do not restate the path rules in the workflow YAML.

PR mode (changed paths on stdin or as args):
  - any file of the engine's folders selects the engine: a page template, a data file or an
    example env file that a test reads can break it as source can
  - package-local CI-relevant paths (source, tests, pyproject, Dockerfile, uv.lock)
    select exactly that package directory
  - the workflow file, or other CI-relevant paths outside these, select every discovered
    package (shared CI / build inputs)
  - unrelated paths select nothing (empty matrix; ci-ok still reports)

Push-to-main mode (``--all``): every discovered package, no path filter.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# Relative package dir as used for matrix.svc / working-directory.
_PACKAGE_DIR_RE = re.compile(r"^(?:\.|[a-z][a-z0-9/-]{1,127})$")

ENGINE = "."
_ENGINE_FOLDERS = ("src/", "tests/", "scripts/", "deploy/", "examples/", "oldnames/")

# CI-relevant under a package root (and, outside one, as shared full-matrix inputs).
# uv.lock is intentional: dependabot / lock-only dependency PRs must select the package.
_RELEVANT_RE = re.compile(
    r"(?:\.py$|/tests/|(?:^|/)pyproject\.toml$|(?:^|/)Dockerfile$|(?:^|/)uv\.lock$|(?:^|/)requirements-test\.txt$)"
)

_FULL_MATRIX_PATHS = frozenset(
    {
        ".github/workflows/ci.yml",
    }
)


def normalize_path(path: str) -> str:
    """Repo-relative path with forward slashes, no leading ``./``."""
    p = path.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def discover_packages(repo_root: Path) -> list[str]:
    """The engine, then the sorted dirs under ``tooling/`` that hold a ``pyproject.toml``."""
    found = [ENGINE] if (repo_root / "pyproject.toml").is_file() else []
    for pyproject in sorted((repo_root / "tooling").glob("*/pyproject.toml")):
        rel = pyproject.parent.relative_to(repo_root).as_posix()
        if _PACKAGE_DIR_RE.match(rel):
            found.append(rel)
    return found


def is_ci_relevant(path: str) -> bool:
    """Whether ``path`` matches the CI-relevant filename contract."""
    return bool(_RELEVANT_RE.search(path))


def package_for_path(path: str, packages: list[str]) -> str | None:
    """Return the package root ``path`` lives under, or None."""
    # Longest prefix first so a future nested layout still picks the leaf.
    for pkg in sorted(packages, key=len, reverse=True):
        if path == pkg or path.startswith(pkg + "/"):
            return pkg
    return None


def classify_changed_paths(
    changed_paths: list[str],
    packages: list[str],
) -> list[str]:
    """Map changed repo paths to the matrix package list (sorted, unique).

    Empty means skip the service matrix on purpose (docs-only, noise paths, etc.).
    """
    if not packages:
        return []

    selected: set[str] = set()
    full = False

    for raw in changed_paths:
        path = normalize_path(raw)
        if not path:
            continue

        if path in _FULL_MATRIX_PATHS:
            full = True
            break

        if path.startswith(_ENGINE_FOLDERS) and ENGINE in packages:
            selected.add(ENGINE)
            continue

        pkg = package_for_path(path, packages)
        if pkg is not None:
            # Only package-local CI-relevant files select that package.
            if is_ci_relevant(path):
                selected.add(pkg)
            continue

        # Under tooling/ but not a known package dir (renamed, removed, typo): ignore.
        # Do not treat these as shared inputs - that would mask classification misses.
        if path == "tooling" or path.startswith("tooling/"):
            continue

        # CI-relevant path outside tooling packages: shared CI/build input, full matrix.
        if is_ci_relevant(path):
            full = True
            break

    if full:
        return list(packages)
    return sorted(selected)


def services_json(services: list[str]) -> str:
    return json.dumps(services, separators=(",", ":"))


def _read_changed_paths(args_paths: list[str]) -> list[str]:
    if args_paths:
        return list(args_paths)
    if sys.stdin.isatty():
        return []
    return [line.strip() for line in sys.stdin if line.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Classify changed paths into the CI package matrix."
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root (default: parent of tools/)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Emit every discovered package (push-to-main / full matrix)",
    )
    parser.add_argument(
        "paths",
        nargs="*",
        help="Changed paths (default: stdin, one per line)",
    )
    args = parser.parse_args(argv)

    repo_root = args.repo_root
    if repo_root is None:
        repo_root = Path(__file__).resolve().parent.parent
    repo_root = repo_root.resolve()

    packages = discover_packages(repo_root)
    if args.all:
        services = list(packages)
    else:
        services = classify_changed_paths(_read_changed_paths(args.paths), packages)

    # Validate the same way the workflow used to before GITHUB_OUTPUT.
    services = [s for s in services if _PACKAGE_DIR_RE.match(s)]
    print(services_json(services))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
