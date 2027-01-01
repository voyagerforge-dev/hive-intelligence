"""Hive refuses a corpus whose schema it does not support, instead of comparing exact package
versions: when `hive serve` builds its server, and when a sync script asks `hive corpus schema`.
"""
from __future__ import annotations

import io
from pathlib import Path

import pytest

from hive.corpus import schema
from hive.serve.config import Settings
from hive.serve.mcp_app import build_mcp
from tests.corpus.builders import OPEN, corpus, write


def serve(root: Path, **settings: str):
    return build_mcp(Settings(_env_file=None, tool_profile="retrieval",
                              concepts_dir=str(root / "concepts"), **settings), None)


def declare(root: Path, number: int) -> None:
    write(root, "corpus-manifest.yaml", f"schema: {number}\nfolders: {{concepts: concepts}}\n")


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    monkeypatch.delenv("CORPUS_DIR", raising=False)
    return corpus(tmp_path / "corpus", OPEN)


@pytest.mark.parametrize("named", [False, True], ids=["beside concepts", "CORPUS_DIR"])
def test_the_server_takes_a_supported_schema_and_refuses_another(named, root):
    settings = {"corpus_dir": str(root)} if named else {}
    serve(root, **settings)
    declare(root, 2)
    with pytest.raises(SystemExit, match="corpus schema 2 is not supported; this Hive supports "
                                         "schema 1"):
        serve(root, **settings)


def test_a_corpus_that_states_no_schema_is_served_as_before(root):
    (root / "corpus-manifest.yaml").unlink()
    serve(root)


def test_the_folders_served_are_the_settings_not_the_manifest_map(root):
    """A deployment stages the corpus under its own names, so the map's folders need not exist."""
    write(root, "corpus-manifest.yaml", "schema: 1\nfolders: {concepts: concepts, records: none}\n")
    serve(root, corpus_dir=str(root))


def test_corpus_dir_requires_a_manifest_and_a_folder(root, tmp_path):
    (root / "corpus-manifest.yaml").unlink()
    with pytest.raises(SystemExit, match="corpus-manifest.yaml: there is no such file"):
        serve(root, corpus_dir=str(root))
    with pytest.raises(SystemExit, match="CORPUS_DIR=.* is not a directory"):
        serve(root, corpus_dir=str(tmp_path / "gone"))


def test_the_server_reads_corpus_dir_from_the_environment(root, monkeypatch):
    monkeypatch.setenv("CORPUS_DIR", str(root))
    assert Settings(_env_file=None).corpus_dir == str(root)


@pytest.mark.parametrize("source", ["root", "file", "stdin"])
def test_the_schema_command_answers_for_a_script(source, root, capsys, monkeypatch):
    def ask() -> int:
        if source == "root":
            return schema.main(["--root", str(root)])
        text = (root / "corpus-manifest.yaml").read_text()
        monkeypatch.setattr("sys.stdin", io.StringIO(text))
        target = "-" if source == "stdin" else str(root / "corpus-manifest.yaml")
        return schema.main(["--manifest", target])

    assert ask() == 0
    assert "corpus schema 1 is supported" in capsys.readouterr().out
    declare(root, 2)
    with pytest.raises(SystemExit, match="schema 2 is not supported"):
        ask()


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_manifest_path_names_the_flag(value, root, capsys, monkeypatch):
    monkeypatch.chdir(root)
    with pytest.raises(SystemExit) as refused:
        schema.main(["--manifest", value])
    assert refused.value.code == 2
    assert "--manifest is empty" in capsys.readouterr().err


@pytest.mark.parametrize(("content", "problem"), [
    (None, "there is no such file"),
    (b"\xff\xfe", "cannot be read"),
], ids=["missing", "not text"])
def test_an_unreadable_manifest_path_names_the_flag(content, problem, tmp_path):
    path = tmp_path / "manifest.yaml"
    if content is not None:
        path.write_bytes(content)
    with pytest.raises(SystemExit) as refused:
        schema.main(["--manifest", str(path)])
    assert str(refused.value).startswith(f"--manifest {path}: {problem}")


@pytest.mark.parametrize("folder", ['""', '"."', "../cards", "/srv/cards", "C:/cards",
                                    '"cards\\\\shared"'])
def test_a_manifest_alone_may_not_name_a_folder_outside_the_corpus(folder, root, monkeypatch):
    """The sync script and the server read the manifest without opening its folders."""
    text = f"schema: 1\nfolders: {{concepts: concepts, records: {folder}}}\n"
    write(root, "corpus-manifest.yaml", text)
    with pytest.raises(SystemExit, match="folders.records: .*must name a folder inside the corpus"):
        serve(root)
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    with pytest.raises(SystemExit, match="folders.records: .*must name a folder inside the corpus"):
        schema.main(["--manifest", "-"])
