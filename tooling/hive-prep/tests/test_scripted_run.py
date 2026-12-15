"""hive-prep is deprecated and planned for removal in a later release, while every existing
command keeps working for current consumers and emits a DeprecationWarning on startup.

Source of the intent: the deprecation recorded in docs/deprecated.md#hive-prep.
"""
from __future__ import annotations

import os
import subprocess
import sys

from hiveprep.cli import cli

EXPECTED_WARNING = (
    "hive-prep is deprecated and will be removed in a later release. "
    "Use hive-ingest instead."
)

PLAN = """\
scope: demo
corpus_root: {root}
subtree: ""
include:
  - path: db/allocate.sql
    product: widget
    platform: demo
    version: "1.0"
    doc_type: functional-flow
exclude: []
"""


def test_every_command_runs_in_a_scripted_run_and_emits_deprecation_warning(tmp_path):
    source = tmp_path / "source"
    (source / "db").mkdir(parents=True)
    (source / "db" / "allocate.sql").write_text("select 1;\n")
    plan = tmp_path / "curation.yaml"
    plan.write_text(PLAN.format(root=source))
    atomic = tmp_path / "work" / "atomic"
    route = [
        ["scan", str(source), "-o", str(tmp_path / "inventory.csv"), "--no-progress"],
        ["dups", str(source), "-o", str(tmp_path / "dups.yaml")],
        ["validate-plan", str(plan)],
        ["dedup-formats", str(plan)],
        ["normalize", "--plan", str(plan), "--work", str(tmp_path / "work")],
        ["route", "--plan", str(plan), "--work", str(tmp_path / "work")],
        ["transform", "--plan", str(plan), "--work", str(tmp_path / "work")],
        ["stamp", "--plan", str(plan), "--atomic", str(atomic)],
        ["validate-atomic", str(atomic)],
    ]
    # Every command in the Click group is exercised end-to-end.
    assert sorted(args[0] for args in route) == sorted(cli.commands)
    env = {k: v for k, v in os.environ.items()
           if k not in ("CORPUS_PROFILE", "CORPUS_ROOT", "DOCLING_BASE", "PYTHONWARNINGS")}

    for args in route:
        run = subprocess.run(
            [sys.executable, "-m", "hiveprep.cli", *args],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, check=False)
        assert run.returncode == 0, f"{args[0]}: {run.stdout}{run.stderr}"
        assert f"DeprecationWarning: {EXPECTED_WARNING}" in run.stderr, (args[0], run.stderr)
        assert run.stderr.count("DeprecationWarning") == 1, (args[0], run.stderr)

    assert list(atomic.glob("*.md")), "the scripted run produced no atomic markdown"
