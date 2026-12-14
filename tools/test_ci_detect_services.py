"""Regression tests for the CI path-to-package classifier.

Run locally (not part of a tooling package suite):

    python -m pytest tools/test_ci_detect_services.py -v
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = Path(__file__).resolve().parent
SCRIPT = TOOLS_DIR / "ci_detect_services.py"

sys.path.insert(0, str(TOOLS_DIR))
from ci_detect_services import (
    classify_changed_paths,
    discover_packages,
    is_ci_relevant,
    normalize_path,
    package_for_path,
    services_json,
)

# Fixed fixture set so tests do not depend on whatever is checked out under tooling/.
FIXTURE_PACKAGES = [
    "tooling/hive-author",
    "tooling/hive-dbparse",
    "tooling/hive-gen",
    "tooling/hive-prep",
    "tooling/hive-serve",
    "tooling/hive-zendesk",
]


@pytest.fixture
def packages() -> list[str]:
    return list(FIXTURE_PACKAGES)


def test_normalize_path() -> None:
    assert normalize_path("./tooling/hive-serve/uv.lock") == "tooling/hive-serve/uv.lock"
    assert normalize_path(r"tooling\hive-serve\uv.lock") == "tooling/hive-serve/uv.lock"


def test_is_ci_relevant_includes_lockfile_and_source() -> None:
    assert is_ci_relevant("tooling/hive-serve/uv.lock")
    assert is_ci_relevant("tooling/hive-serve/hiveserve/app.py")
    assert is_ci_relevant("tooling/hive-serve/tests/test_x.py")
    assert is_ci_relevant("tooling/hive-serve/pyproject.toml")
    assert is_ci_relevant("tooling/hive-serve/Dockerfile")
    assert is_ci_relevant("tooling/hive-reader/requirements-test.txt")
    assert not is_ci_relevant("tooling/hive-serve/README.md")
    assert not is_ci_relevant("docs/guides/serving-cards.md")


def test_package_for_path(packages: list[str]) -> None:
    assert package_for_path("tooling/hive-serve/uv.lock", packages) == "tooling/hive-serve"
    assert package_for_path("tooling/hive-author/hiveauthor/x.py", packages) == (
        "tooling/hive-author"
    )
    assert package_for_path("docs/readme.md", packages) is None
    assert package_for_path("tooling/no-such-pkg/uv.lock", packages) is None


def test_package_lockfile_only_selects_exactly_that_package(packages: list[str]) -> None:
    for pkg in packages:
        got = classify_changed_paths([f"{pkg}/uv.lock"], packages)
        assert got == [pkg], f"{pkg}/uv.lock must select exactly [{pkg}], got {got}"


def test_package_source_only_selects_exactly_that_package(packages: list[str]) -> None:
    got = classify_changed_paths(
        ["tooling/hive-serve/hiveserve/resolver.py"],
        packages,
    )
    assert got == ["tooling/hive-serve"]

    got = classify_changed_paths(
        ["tooling/hive-author/tests/test_cli.py"],
        packages,
    )
    assert got == ["tooling/hive-author"]


def test_multiple_package_locks_select_each(packages: list[str]) -> None:
    got = classify_changed_paths(
        [
            "tooling/hive-serve/uv.lock",
            "tooling/hive-author/uv.lock",
            "tooling/hive-gen/uv.lock",
        ],
        packages,
    )
    assert got == [
        "tooling/hive-author",
        "tooling/hive-gen",
        "tooling/hive-serve",
    ]


def test_shared_workflow_file_selects_full_matrix(packages: list[str]) -> None:
    got = classify_changed_paths(
        [".github/workflows/ci.yml"],
        packages,
    )
    assert got == packages


def test_shared_ci_relevant_outside_package_selects_full_matrix(
    packages: list[str],
) -> None:
    # A CI-relevant path that is not under tooling/<pkg>/ is a shared input.
    got = classify_changed_paths(["tools/ci_detect_services.py"], packages)
    assert got == packages

    got = classify_changed_paths(["Dockerfile"], packages)
    assert got == packages


def test_unrelated_docs_select_empty(packages: list[str]) -> None:
    assert classify_changed_paths(["docs/reference/hive-serve.md"], packages) == []
    assert classify_changed_paths(["README.md"], packages) == []
    assert classify_changed_paths(["CONTRIBUTING.md"], packages) == []
    # Package README is not CI-relevant either.
    assert classify_changed_paths(["tooling/hive-serve/README.md"], packages) == []


def test_malformed_and_renamed_paths(packages: list[str]) -> None:
    # Unknown package directory: not in the discovered set → ignored (not full matrix).
    assert classify_changed_paths(["tooling/hive-unknown/uv.lock"], packages) == []
    # Wrong case / non-matching layout under tooling: no package prefix match.
    assert classify_changed_paths(["tooling/Hive-Serve/uv.lock"], packages) == []
    # Lockfile at repo root is CI-relevant but outside a package → full matrix.
    assert classify_changed_paths(["uv.lock"], packages) == packages
    # Empty / whitespace-only entries ignored.
    assert classify_changed_paths(["", "  ", "docs/x.md"], packages) == []
    # Mix of noise and one real lock: still that package only.
    assert classify_changed_paths(
        ["docs/a.md", "tooling/hive-prep/uv.lock", "README.md"],
        packages,
    ) == ["tooling/hive-prep"]


def test_services_json_stable() -> None:
    assert services_json([]) == "[]"
    assert services_json(["tooling/hive-serve"]) == '["tooling/hive-serve"]'


def test_discover_packages_matches_repo_layout() -> None:
    found = discover_packages(REPO_ROOT)
    assert found, "expected tooling packages in this checkout"
    assert "tooling/hive-serve" in found
    assert "tooling/hive-author" in found
    assert "tooling/hive-reader" in found
    for rel in found:
        assert (REPO_ROOT / rel / "pyproject.toml").is_file()
        assert rel.startswith("tooling/")


def test_cli_lockfile_only_nonempty_matrix() -> None:
    """End-to-end: stdin lock path → non-empty JSON matrix with exactly that package."""
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(REPO_ROOT)],
        input="tooling/hive-serve/uv.lock\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    services = json.loads(proc.stdout.strip())
    assert services == ["tooling/hive-serve"]


def test_cli_docs_only_empty_matrix() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(REPO_ROOT)],
        input="docs/only.md\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip()) == []


def test_cli_all_emits_every_package() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(REPO_ROOT), "--all"],
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    services = json.loads(proc.stdout.strip())
    assert services == discover_packages(REPO_ROOT)
    assert "tooling/hive-serve" in services
    assert "tooling/hive-author" in services


def test_matrix_nonempty_for_every_real_package_lockfile() -> None:
    """Each real package lockfile alone must produce a non-empty one-entry matrix."""
    packages = discover_packages(REPO_ROOT)
    assert packages
    for pkg in packages:
        lock = f"{pkg}/uv.lock"
        got = classify_changed_paths([lock], packages)
        assert got == [pkg], f"{lock} -> {got}"
