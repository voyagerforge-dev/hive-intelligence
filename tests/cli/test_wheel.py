"""Every job ships in the one wheel and runs as a subcommand of `hive`.

The intent is one distribution whose one command runs each job. Both halves are checked against a
REAL wheel, built here, rather than against the source tree or the development environment: a
module or data file left outside the wheel works perfectly in a checkout and reaches nobody.
"""
from __future__ import annotations

import configparser
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from hive.cli import GROUPS, JOBS

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "src"

COMMANDS = [(name,) for name in JOBS] + [
    (group, name) for group, (_, names) in GROUPS.items() for name in names]


@pytest.fixture(scope="module")
def wheel(tmp_path_factory) -> Path:
    """Build a real wheel, in process and offline.

    hatchling is called through its PEP 517 hook rather than through `python -m build` or
    `uv build`: both of those shell out and resolve a build environment from the network.
    hatchling is in the `dev` extra for exactly this, so a missing one is a broken environment
    and is a failure, not a skip.
    """
    try:
        from hatchling.build import build_wheel
    except ImportError as exc:  # pragma: no cover - environment, not behaviour
        pytest.fail(f"hatchling is needed to build the wheel under test ({exc}). "
                    "It is declared in the `dev` extra.")

    out = tmp_path_factory.mktemp("wheel")
    cwd = Path.cwd()
    os.chdir(ROOT)  # hatchling reads pyproject.toml from the working directory
    try:
        name = build_wheel(str(out))
    finally:
        os.chdir(cwd)
    return out / name


@pytest.fixture(scope="module")
def unpacked(wheel: Path, tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("unpacked")
    with zipfile.ZipFile(wheel) as z:
        z.extractall(root)
    return root


def test_the_wheel_carries_every_file_of_the_package(wheel: Path):
    """Pages, schemas, skill texts and instructions are read at run time, beside the modules."""
    source = {p.relative_to(SOURCE).as_posix() for p in (SOURCE / "hive").rglob("*")
              if p.is_file() and "__pycache__" not in p.parts}
    with zipfile.ZipFile(wheel) as z:
        shipped = set(z.namelist())
    assert not source - shipped


def test_the_wheel_installs_the_hive_command_and_no_other(wheel: Path):
    with zipfile.ZipFile(wheel) as z:
        entry = next(n for n in z.namelist() if n.endswith(".dist-info/entry_points.txt"))
        parser = configparser.ConfigParser()
        parser.read_string(z.read(entry).decode())
    assert dict(parser["console_scripts"]) == {"hive": "hive.cli:main"}


def test_every_public_card_tool_is_a_subcommand():
    """A module whose name starts with an underscore is a private helper, not a command."""
    on_disk = {f"hive.gen.scripts.{p.stem}" for p in (SOURCE / "hive/gen/scripts").glob("*.py")
               if not p.stem.startswith("_")}
    assert on_disk
    assert on_disk == {module for _, names in GROUPS.values() for module in names.values()
                       if module.startswith("hive.gen.")}


@pytest.fixture(scope="module")
def elsewhere(tmp_path_factory) -> Path:
    """An empty directory to run from: `python -c` puts the working directory on sys.path, and
    the card tools read a corpus profile from it."""
    return tmp_path_factory.mktemp("elsewhere")


def _hive(argv: list[str], unpacked: Path, cwd: Path, prelude: str = "") \
        -> subprocess.CompletedProcess[str]:
    program = ("import sys, hive; print(hive.__file__, file=sys.stderr); "
               f"{prelude}from hive.cli import main; sys.exit(main({argv!r}))")
    return subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, cwd=cwd, check=False,
        timeout=60, env={**os.environ, "PYTHONPATH": str(unpacked)})


@pytest.mark.parametrize("command", COMMANDS, ids=" ".join)
def test_every_subcommand_runs_from_the_wheel(command, unpacked: Path, elsewhere: Path):
    proc = _hive([*command, "--help"], unpacked, elsewhere)
    assert proc.returncode == 0, proc.stderr
    assert str(unpacked) in proc.stderr, f"hive resolved outside the wheel:\n{proc.stderr}"
    assert proc.stdout.startswith(f"usage: hive {' '.join(command)}"), proc.stdout


@pytest.mark.parametrize(("command", "missing", "extra"), [
    ("serve", "fastapi", "serve"),
    ("app", "psycopg", "app"),
    ("ingest", "lxml", "ingest"),
])
def test_a_job_whose_extra_is_missing_names_the_extra(command, missing, extra, unpacked: Path,
                                                      elsewhere: Path):
    proc = _hive([command, "--help"], unpacked, elsewhere,
                 prelude=f"sys.modules[{missing!r}] = None; ")
    assert proc.returncode == 1, proc.stderr
    assert f"pip install 'vf-hive[{extra}]'" in proc.stderr
    assert "Traceback" not in proc.stderr


def test_the_search_index_builds_from_the_wheel_with_the_base_install(
        unpacked: Path, elsewhere: Path, tmp_path: Path):
    """`hive serve` reads the index, and the machine that builds it need not serve."""
    card = tmp_path / "concepts" / "widget" / "calibration.md"
    card.parent.mkdir(parents=True)
    card.write_text("---\ntitle: Calibration\n---\n\nTolerance.\n")
    out = tmp_path / "corpus.sqlite"
    proc = _hive(["index", "build", "--concepts", str(tmp_path / "concepts"), "--clients", "",
                  "--records", "", "--out", str(out)], unpacked, elsewhere,
                 prelude="sys.modules.update(dict.fromkeys("
                         "['fastapi', 'mcp', 'psycopg', 'uvicorn', 'prometheus_client'])); ")
    assert proc.returncode == 0, proc.stderr
    assert str(unpacked) in proc.stderr, f"hive resolved outside the wheel:\n{proc.stderr}"
    assert '"cards": 1,' in proc.stdout
    assert out.is_file()


def test_the_version_is_the_distribution_version(unpacked: Path, elsewhere: Path):
    proc = _hive(["--version"], unpacked, elsewhere)
    metadata = next(unpacked.glob("*.dist-info")) / "METADATA"
    declared = next(line for line in metadata.read_text(encoding="utf-8").splitlines()
                    if line.startswith("Version: ")).split()[1]
    assert proc.stdout == f"hive {declared}\n", proc.stderr


@pytest.mark.parametrize("argv", [[], ["nonsense"], ["cards"], ["cards", "nonsense"]])
def test_an_incomplete_or_unknown_command_exits_2_with_the_usage(argv, unpacked: Path,
                                                                 elsewhere: Path):
    proc = _hive(argv, unpacked, elsewhere)
    assert proc.returncode == 2
    assert "usage: hive" in proc.stderr
