"""`hive corpus install`: the pinned engine in a new virtualenv, and proof that it is what came.

The pin is checked before pip runs, so a redirected source is refused before anything resolves it.
A CI job needs no engine first: `pipx run --spec vf-hive hive corpus install` runs this from the
newest release, which installs the pinned one.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path

from hive.corpus.manifest import ROOT_HELP, corpus_root
from hive.corpus.pin import installed_problems, read_pin, report

DEFAULT_VENV = ".engine-venv"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hive corpus install",
        description="Build a virtualenv that holds exactly the engine the corpus pins. Under "
                    "GitHub Actions, also set ENGINE_PYTHON for the job.")
    parser.add_argument("venv", nargs="?", default=DEFAULT_VENV,
                        help=f"relative to the corpus folder (default {DEFAULT_VENV})")
    parser.add_argument("--root", help=ROOT_HELP)
    args = parser.parse_args(argv)
    root = corpus_root(args.root)
    if not args.venv.strip():
        parser.error("the virtualenv path is empty")
    versions, requirements, problems = read_pin(root)
    if problems:
        return report(problems)
    target = root / args.venv
    # This removes what is there, so it removes nothing that is not a virtualenv.
    if target.is_symlink() or (target.exists() and not (target / "pyvenv.cfg").is_file()):
        return report([f"{target} exists and is not a virtualenv, so it is not removed"])
    if Path(sys.prefix).resolve() == target.resolve():
        return report([(f"this command runs from {target}, which it would remove; run it with "
                        "another hive, such as `pipx run --spec vf-hive hive corpus install`")])
    try:
        if target.exists():
            # A virtualenv left from an earlier pin must not be what a job runs against.
            shutil.rmtree(target)
        venv.create(target, with_pip=True, symlinks=os.name != "nt")
    except OSError as error:
        return report([f"the virtualenv {target} cannot be made: {error}"])
    python = str((target / ("Scripts/python.exe" if os.name == "nt" else "bin/python")).absolute())
    pip = [python, "-m", "pip", "install", "--quiet", "--disable-pip-version-check"]
    for command in ([*pip, "--upgrade", "pip"], [*pip, *requirements]):
        if subprocess.run(command, check=False).returncode != 0:
            return report(["pip failed, so the engine is not installed"])
    # pip resolving the pin is not the same claim as the environment holding it.
    problems = installed_problems(python, versions)
    if problems:
        return report(problems)
    if github_env := os.environ.get("GITHUB_ENV"):
        with open(github_env, "a", encoding="utf-8") as handle:
            handle.write(f"ENGINE_PYTHON={python}\n")
    print(python)
    return 0
