"""hive-prep is not deprecated: it stays the tool library and the route for scripted runs, so
every command of that route still works and none of them says it is going away.

Source of the intent: "What still uses hive-prep" in docs/reference/hive-prep.md.
"""
from __future__ import annotations

import os
import subprocess
import sys

from hiveprep.cli import cli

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


def test_every_command_runs_in_a_scripted_run_without_a_deprecation_notice(tmp_path):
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
    # A command added to the group has to be added to the route, or be deprecated on purpose.
    assert sorted(args[0] for args in route) == sorted(cli.commands)
    env = {k: v for k, v in os.environ.items()
           if k not in ("CORPUS_PROFILE", "CORPUS_ROOT", "DOCLING_BASE", "PYTHONWARNINGS")}

    for args in route:
        run = subprocess.run(
            [sys.executable, "-W", "always::DeprecationWarning", "-m", "hiveprep.cli", *args],
            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60, check=False)
        assert run.returncode == 0, f"{args[0]}: {run.stdout}{run.stderr}"
        assert "removed in a later release" not in run.stdout + run.stderr, args[0]

    assert list(atomic.glob("*.md")), "the scripted run produced no atomic markdown"
