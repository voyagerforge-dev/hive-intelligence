"""The old import names reach the modules that moved, as the replacement map promises.

Source of the intent: the replacement map in docs/deprecated.md#old-distribution-names. The
published old-name packages run `alias(...)` in their `__init__.py`; these tests make the same
call in a fresh interpreter, so they need no old-name package in the tree.
"""
from __future__ import annotations

import importlib.util
import subprocess
import sys

ALIAS = "from hive.core.renamed import alias; alias('hivegen', 'hive.gen'); "


def test_running_an_old_module_name_sets_the_file_of_the_new_module(tmp_path):
    program = (ALIAS + "import runpy; "
               "print(runpy.run_module('hivegen.scripts.citation_lint', run_name='probe')"
               "['__file__'])")
    proc = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, cwd=tmp_path, check=False,
        timeout=60)

    new = importlib.util.find_spec("hive.gen.scripts.citation_lint")
    assert proc.stdout == f"{new.origin}\n", proc.stderr


def test_an_old_name_for_a_module_moved_to_core_still_imports(tmp_path):
    program = (ALIAS + "from hivegen import corpus; import hivegen.corpus; "
               "from hivegen.corpus import require_dir; from hive.core import corpus as new; "
               "print(corpus is new, hivegen.corpus is new, require_dir is new.require_dir)")
    proc = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, cwd=tmp_path, check=False,
        timeout=60)

    assert proc.stdout == "True True True\n", proc.stderr
