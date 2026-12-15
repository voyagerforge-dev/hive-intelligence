"""hive-prep is deprecated, and starting its CLI has to say so where an operator
can see it under Python's default warning filters.

Source of the intent: the deprecation recorded in docs/deprecated.md#hive-prep.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

EXPECTED_WARNING = (
    "hive-prep is deprecated and will be removed in a later release. "
    "Use hive-ingest instead."
)


def _clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k != "PYTHONWARNINGS"}


def _console_script() -> str:
    candidate = Path(sys.executable).with_name("hiveprep")
    assert candidate.is_file(), f"installed hiveprep console script not found beside {sys.executable}"
    return str(candidate)


@pytest.mark.parametrize(
    "cmd_factory",
    [
        lambda: [_console_script(), "--help"],
        lambda: [_console_script(), "--version"],
        lambda: [sys.executable, "-m", "hiveprep.cli", "--help"],
    ],
    ids=["console-help", "console-version", "module-cli"],
)
def test_starting_hiveprep_shows_deprecation_warning_under_default_filters(tmp_path, cmd_factory):
    run = subprocess.run(
        cmd_factory(),
        cwd=tmp_path,
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    assert f"DeprecationWarning: {EXPECTED_WARNING}" in run.stderr
    assert run.stderr.count("DeprecationWarning") == 1, run.stderr

