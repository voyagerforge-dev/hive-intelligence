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

# Fixed fixture set so tests do not depend on whatever is checked out.
FIXTURE_PACKAGES = [
    ".",
    "tooling/hive-prep",
    "tooling/hive-reader",
]


@pytest.fixture
def packages() -> list[str]:
    return list(FIXTURE_PACKAGES)


def test_normalize_path() -> None:
    assert normalize_path("./tooling/hive-prep/uv.lock") == "tooling/hive-prep/uv.lock"
    assert normalize_path(r"tooling\hive-prep\uv.lock") == "tooling/hive-prep/uv.lock"


def test_is_ci_relevant_includes_lockfile_and_source() -> None:
    assert is_ci_relevant("tooling/hive-prep/uv.lock")
    assert is_ci_relevant("tooling/hive-prep/hiveprep/cli.py")
    assert is_ci_relevant("tooling/hive-prep/tests/test_x.py")
    assert is_ci_relevant("tooling/hive-prep/pyproject.toml")
    assert is_ci_relevant("tooling/hive-reader/Dockerfile")
    assert is_ci_relevant("tooling/hive-reader/requirements-test.txt")
    assert not is_ci_relevant("tooling/hive-prep/README.md")
    assert not is_ci_relevant("docs/guides/serving-cards.md")


def test_package_for_path(packages: list[str]) -> None:
    assert package_for_path("tooling/hive-prep/uv.lock", packages) == "tooling/hive-prep"
    assert package_for_path("tooling/hive-reader/hive_reader/x.py", packages) == (
        "tooling/hive-reader"
    )
    assert package_for_path("docs/readme.md", packages) is None
    assert package_for_path("tooling/no-such-pkg/uv.lock", packages) is None


@pytest.mark.parametrize("path", [
    "src/hive/serve/resolver.py",
    "src/hive/app/templates/base.html",
    "tests/serve/fixtures/corpus/concepts/widget/calibration-routine.md",
    "scripts/corpus/run_pipeline.sh",
    "deploy/serve/Dockerfile",
    "examples/serve.env.example",
    "oldnames/hive-gen/pyproject.toml",
])
def test_a_file_of_the_engine_selects_exactly_the_engine(path, packages: list[str]) -> None:
    assert classify_changed_paths([path], packages) == ["."]


def test_package_local_paths_select_exactly_that_package(packages: list[str]) -> None:
    assert classify_changed_paths(
        ["tooling/hive-prep/hiveprep/cli.py"], packages) == ["tooling/hive-prep"]
    assert classify_changed_paths(
        ["tooling/hive-reader/tests/test_x.py"], packages) == ["tooling/hive-reader"]
    assert classify_changed_paths(
        ["src/hive/cli.py", "tooling/hive-reader/Dockerfile"], packages
    ) == [".", "tooling/hive-reader"]


@pytest.mark.parametrize("path", [
    ".github/workflows/ci.yml",
    # Shared build inputs: the engine's project file and the one lock, which hive-prep is in.
    "pyproject.toml",
    "uv.lock",
    "tools/ci_detect_services.py",
])
def test_a_shared_input_selects_the_full_matrix(path, packages: list[str]) -> None:
    assert classify_changed_paths([path], packages) == packages


def test_unrelated_docs_select_empty(packages: list[str]) -> None:
    assert classify_changed_paths(["docs/reference/hive-serve.md"], packages) == []
    assert classify_changed_paths(["README.md"], packages) == []
    assert classify_changed_paths(["CONTRIBUTING.md"], packages) == []
    # Package README is not CI-relevant either.
    assert classify_changed_paths(["tooling/hive-prep/README.md"], packages) == []


def test_malformed_and_renamed_paths(packages: list[str]) -> None:
    # Unknown package directory: not in the discovered set → ignored (not full matrix).
    assert classify_changed_paths(["tooling/hive-unknown/uv.lock"], packages) == []
    # Wrong case / non-matching layout under tooling: no package prefix match.
    assert classify_changed_paths(["tooling/Hive-Prep/uv.lock"], packages) == []
    # Empty / whitespace-only entries ignored.
    assert classify_changed_paths(["", "  ", "docs/x.md"], packages) == []
    # Mix of noise and one real lock: still that package only.
    assert classify_changed_paths(
        ["docs/a.md", "tooling/hive-prep/uv.lock", "README.md"],
        packages,
    ) == ["tooling/hive-prep"]


def test_services_json_stable() -> None:
    assert services_json([]) == "[]"
    assert services_json(["."]) == '["."]'


def test_discover_packages_matches_repo_layout() -> None:
    found = discover_packages(REPO_ROOT)
    assert found == [".", "tooling/hive-prep", "tooling/hive-reader"]


def _matrix_of(changed: str) -> list[str]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(REPO_ROOT)],
        input=changed + "\n",
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip())


def test_cli_source_change_emits_the_engine() -> None:
    assert _matrix_of("src/hive/cli.py") == ["."]


def test_cli_docs_only_empty_matrix() -> None:
    assert _matrix_of("docs/only.md") == []


def test_cli_all_emits_every_package() -> None:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--repo-root", str(REPO_ROOT), "--all"],
        text=True,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout.strip()) == discover_packages(REPO_ROOT)
