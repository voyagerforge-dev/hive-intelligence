"""`hive corpus pin` and `hive corpus install`: a corpus pins one published Hive version, nothing it
commits redirects where that comes from, and a job's environment is proved to be the pin. Intent:
Hive has one tested version of the engine guard and installer that corpora rely on.
"""
from __future__ import annotations

import os
import subprocess
import sys
import venv
import zipfile
from pathlib import Path

import pytest

from hive.corpus import install, pin
from tests.corpus.builders import write

GOOD = """[project]
name = "widget-corpus"
version = "0"
requires-python = ">=3.12"
dependencies = []

[dependency-groups]
engine = [
    "vf-hive[serve,ingest]==9.9.9",
    "vf-hive-prep==9.9.9",
]

[tool.uv]
package = false
"""
ENTRY = '"vf-hive[serve,ingest]==9.9.9"'


def run(root: Path, capsys, *args: str) -> tuple[int, str, str]:
    code = pin.main(["--root", str(root), *args])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def pinned(tmp_path: Path, text: str) -> Path:
    write(tmp_path, "corpus/pyproject.toml", text)
    return tmp_path / "corpus"


@pytest.mark.parametrize("text", [
    GOOD,
    GOOD.replace(ENTRY, '"vf-hive==9.9.9"').replace('    "vf-hive-prep==9.9.9",\n', ""),
    GOOD.replace(ENTRY, '"vf-hive[serve, app]==9.9.9"'),
    GOOD + 'override-dependencies = ["numpy==2.5.2"]\n',
], ids=["with extras", "bare", "spaced extras", "other override"])
def test_one_published_version_is_accepted(text, tmp_path, capsys):
    code, out, err = run(pinned(tmp_path, text), capsys)
    assert code == 0, err
    assert "pins the engine at 9.9.9" in out


def test_requirements_are_the_engine_entries_and_nothing_else(tmp_path, capsys):
    code, out, _ = run(pinned(tmp_path, GOOD), capsys, "--requirements")
    assert code == 0
    assert out == "vf-hive[serve,ingest]==9.9.9\nvf-hive-prep==9.9.9\n"


def _entry(value: str) -> str:
    return GOOD.replace(ENTRY, value)


@pytest.mark.parametrize(("text", "message"), [
    (GOOD + '\n[tool.uv.sources]\nvf-hive = { git = "ssh://git@forge.example/hive.git" }\n',
     "tool.uv.sources"),
    (GOOD + '\n[tool.uv.sources.vf-hive]\ngit = "ssh://git@forge.example/hive.git"\n',
     "tool.uv.sources"),
    (_entry('"vf-hive @ git+ssh://git@forge.example/hive.git"'), "not a plain exact pin"),
    (GOOD + 'index-url = "https://private.invalid/simple"\n', "tool.uv.index-url"),
    (GOOD + 'extra-index-url = ["https://private.invalid/simple"]\n', "extra-index-url"),
    (GOOD + 'find-links = ["https://private.invalid/wheels"]\n', "find-links"),
    (GOOD + '\n[[tool.uv.index]]\nurl = "https://private.invalid/simple"\n', "tool.uv.index"),
    (GOOD + 'some-future-key = "x"\n', "not a key this check recognises"),
    (GOOD + 'override-dependencies = ["httpx @ git+https://private.invalid/x.git"]\n',
     "names a source"),
    (GOOD + 'constraint-dependencies = ["httpx @ https://private.invalid/x.whl"]\n',
     "names a source"),
    (GOOD + 'override-dependencies = ["vf-hive==0.5.0"]\n', "names an engine package"),
    (GOOD + 'override-dependencies = ["VF_Hive==0.5.0"]\n', "names an engine package"),
    (_entry('"vf-hive>=9.9.9"'), "not a plain exact pin"),
    (_entry('"vf-hive==9.9.9.*"'), "not a plain exact pin"),
    (_entry('"vf-hive==9.9.9; python_version > \'3\'"'), "not a plain exact pin"),
    (_entry('"vf-hive==9.9.8"'), "pins more than one version: 9.9.8, 9.9.9"),
    (GOOD.replace(f"    {ENTRY},\n", ""), "does not name vf-hive"),
    (_entry(f'{ENTRY}, "vf-hive==9.9.9"'), "named twice"),
    (_entry(f'{ENTRY}, "vf-hive-serve==9.9.9"'), "unexpected package"),
    (_entry(f'{ENTRY}, "VF_Hive_Zendesk==9.9.9"'), "unexpected package"),
    (_entry(f'{ENTRY}, "requests==2.32.0"'), "unexpected package"),
    (_entry(f'{ENTRY}, {{include-group = "x"}}'), "not a plain exact pin"),
    (GOOD.replace("dependencies = []", 'dependencies = ["requests==2.32.0"]'), "present and empty"),
    (GOOD.replace("dependencies = []\n", ""), "present and empty"),
    (GOOD.replace("[dependency-groups]", "[project.optional-dependencies]\n\n[dependency-groups]"),
     "second dependency surface"),
    (GOOD + '\n[build-system]\nrequires = ["hatchling"]\n', "a corpus builds nothing"),
    (GOOD.replace("[tool.uv]", "dev = []\n\n[tool.uv]"), "unexpected dependency group dev"),
    (GOOD.replace("[dependency-groups]\nengine", "[dependency-groups]\nother"),
     "no `engine` dependency group"),
    ("[project\n", "could not be read"),
])
def test_anything_but_the_pin_is_refused_and_prints_no_requirement(text, message, tmp_path,
                                                                   capsys):
    code, out, err = run(pinned(tmp_path, text), capsys, "--requirements")
    assert code == 1
    assert message in err
    assert out == ""


def test_a_uv_toml_beside_the_pin_is_refused(tmp_path, capsys):
    root = pinned(tmp_path, GOOD)
    write(root, "uv.toml", 'index-url = "https://private.invalid/simple"\n')
    code, _, err = run(root, capsys)
    assert code == 1
    assert "uv.toml beside pyproject.toml" in err


def test_an_empty_corpus_path_names_the_setting(tmp_path, monkeypatch):
    # The working directory holds a good pin: an empty setting must not read it.
    monkeypatch.chdir(pinned(tmp_path, GOOD))
    monkeypatch.setenv("CORPUS_DIR", "")
    for command in (pin.main, install.main):
        with pytest.raises(SystemExit, match="CORPUS_DIR"):
            command([])


# -- the installed environment ----------------------------------------------------------------


def _environment(where: Path, version: str, *, code: bool = True) -> str:
    """A virtualenv that holds the metadata of vf-hive at `version`, and its package if `code`."""
    venv.create(where, with_pip=False, symlinks=os.name != "nt")
    python = where / "bin/python"
    site = Path(subprocess.run(
        [python, "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        capture_output=True, text=True, check=True).stdout.strip())
    write(site, f"vf_hive-{version}.dist-info/METADATA",
          f"Metadata-Version: 2.1\nName: vf-hive\nVersion: {version}\n")
    if code:
        write(site, "hive/__init__.py", "")
    return str(python)


ONLY_HIVE = GOOD.replace('    "vf-hive-prep==9.9.9",\n', "")


@pytest.mark.parametrize(("version", "code", "message"), [
    ("9.9.9", True, ""),
    ("9.9.8", True, "is installed at 9.9.8"),
    ("9.9.9", False, "`import hive` finds nothing"),
])
def test_an_environment_is_accepted_only_when_it_is_the_pin(version, code, message, tmp_path,
                                                            capsys, monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.chdir(tmp_path)
    python = _environment(tmp_path / "env", version, code=code)
    status, _, err = run(pinned(tmp_path, ONLY_HIVE), capsys, "--installed", python)
    assert status == (1 if message else 0), err
    assert message in err


def test_a_source_tree_on_the_path_is_not_the_pin(tmp_path, capsys, monkeypatch):
    python = _environment(tmp_path / "env", "9.9.9")
    write(tmp_path, "tree/hive/__init__.py", "")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "tree"))
    status, _, err = run(pinned(tmp_path, ONLY_HIVE), capsys, "--installed", python)
    assert status == 1
    assert "outside that interpreter's own site-packages" in err


def test_a_missing_package_or_interpreter_is_refused(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.chdir(tmp_path)
    root = pinned(tmp_path, GOOD)
    status, _, err = run(root, capsys, "--installed", _environment(tmp_path / "env", "9.9.9"))
    assert status == 1
    assert "vf-hive-prep is not installed" in err
    missing = str(tmp_path / "no/python")
    status, _, err = run(root, capsys, "--installed", missing)
    assert status == 1
    assert f"--installed {missing} could not be run" in err


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_interpreter_path_names_the_flag(value, tmp_path, capsys):
    with pytest.raises(SystemExit) as refused:
        run(pinned(tmp_path, ONLY_HIVE), capsys, "--installed", value)
    assert refused.value.code == 2
    assert "--installed is empty" in capsys.readouterr().err


# -- install ----------------------------------------------------------------------------------


def _wheel(folder: Path, name: str, package: str, version: str) -> None:
    info = f"{name.replace('-', '_')}-{version}.dist-info"
    files = {
        f"{package}/__init__.py": "",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    files[f"{info}/RECORD"] = "".join(f"{path},,\n" for path in [*files, f"{info}/RECORD"])
    folder.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(folder / f"{name.replace('-', '_')}-{version}-py3-none-any.whl", "w") as z:
        for path, text in files.items():
            z.writestr(path, text)


@pytest.fixture
def index(tmp_path, monkeypatch) -> Path:
    """pip resolves from this folder alone."""
    folder = tmp_path / "index"
    _wheel(folder, "vf-hive", "hive", "9.9.9")
    monkeypatch.setenv("PIP_NO_INDEX", "1")
    monkeypatch.setenv("PIP_FIND_LINKS", str(folder))
    monkeypatch.setenv("PIP_CONFIG_FILE", os.devnull)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    monkeypatch.delenv("GITHUB_ENV", raising=False)
    monkeypatch.chdir(tmp_path)
    return folder


def test_install_builds_a_new_environment_at_the_pin(tmp_path, index, capfd, monkeypatch):
    root = pinned(tmp_path, ONLY_HIVE)
    github = tmp_path / "github.env"
    monkeypatch.setenv("GITHUB_ENV", str(github))
    write(root, ".engine-venv/pyvenv.cfg", "")
    write(root, ".engine-venv/left-over", "an earlier environment")
    assert install.main(["--root", str(root)]) == 0, capfd.readouterr().err
    python = str(root / ".engine-venv/bin/python")
    assert capfd.readouterr().out.strip().splitlines()[-1] == python
    assert github.read_text() == f"ENGINE_PYTHON={python}\n"
    assert not (root / ".engine-venv/left-over").exists()
    # A copied interpreter cannot find libpython on a relocatable Python build.
    assert Path(python).is_symlink()
    assert subprocess.run([python, "-c", "import hive"], check=False).returncode == 0


def test_install_refuses_an_environment_that_imports_other_code(tmp_path, index, capfd, monkeypatch):
    github = tmp_path / "github.env"
    monkeypatch.setenv("GITHUB_ENV", str(github))
    write(tmp_path, "tree/hive/__init__.py", "")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "tree"))
    assert install.main(["--root", str(pinned(tmp_path, ONLY_HIVE))]) == 1
    assert "outside that interpreter's own site-packages" in capfd.readouterr().err
    assert not github.exists()


def test_a_version_the_index_does_not_hold_installs_nothing(tmp_path, index, capfd):
    root = pinned(tmp_path, ONLY_HIVE.replace("9.9.9", "9.9.8"))
    assert install.main(["--root", str(root)]) == 1
    assert "pip failed" in capfd.readouterr().err


def test_a_refused_pin_never_reaches_pip(tmp_path, index, capsys):
    root = pinned(tmp_path, ONLY_HIVE + 'index-url = "https://private.invalid/simple"\n')
    assert install.main(["--root", str(root)]) == 1
    assert "tool.uv.index-url" in capsys.readouterr().err
    assert not (root / ".engine-venv").exists()


@pytest.mark.parametrize("kind", ["folder", "file", "link"])
def test_install_removes_nothing_that_is_not_a_virtualenv(kind, tmp_path, index, capsys):
    root = pinned(tmp_path, ONLY_HIVE)
    write(tmp_path, "precious/pyvenv.cfg" if kind == "link" else "precious/note", "keep")
    if kind == "folder":
        write(root, "target/note", "keep")
    elif kind == "file":
        write(root, "target", "keep")
    else:
        (root / "target").symlink_to(tmp_path / "precious")
    assert install.main(["target", "--root", str(root)]) == 1
    assert "is not a virtualenv" in capsys.readouterr().err
    assert (root / "target").exists()


def test_install_refuses_a_virtualenv_path_under_a_file(tmp_path, index, capsys):
    root = pinned(tmp_path, ONLY_HIVE)
    write(root, "taken", "keep")
    assert install.main(["taken/venv", "--root", str(root)]) == 1
    assert f"the virtualenv {root / 'taken/venv'} cannot be made" in capsys.readouterr().err
    assert (root / "taken").read_text() == "keep"


def test_install_refuses_an_empty_virtualenv_path(tmp_path, index, capsys):
    root = pinned(tmp_path, ONLY_HIVE)
    with pytest.raises(SystemExit) as refused:
        install.main(["", "--root", str(root)])
    assert refused.value.code == 2
    assert "the virtualenv path is empty" in capsys.readouterr().err


def test_install_does_not_remove_the_environment_it_runs_from(tmp_path, index, capsys,
                                                              monkeypatch):
    root = pinned(tmp_path, ONLY_HIVE)
    write(root, ".engine-venv/pyvenv.cfg", "")
    monkeypatch.setattr(sys, "prefix", str(root / ".engine-venv"))
    assert install.main(["--root", str(root)]) == 1
    assert "which it would remove" in capsys.readouterr().err
    assert (root / ".engine-venv/pyvenv.cfg").is_file()
