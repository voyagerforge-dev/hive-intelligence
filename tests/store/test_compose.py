"""`hive index build` over reviewed cards and a snapshot of the corpus store.

Intent, from the request for a corpus store: the index build accepts a cards folder plus a store
snapshot. The cards and records are the synthetic ones of the serving fixtures, and the database
cards are what `hive dbparse` writes from an invented schema.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import anyio
import pytest

from hive.dbparse.run import main as dbparse
from hive.gen.scripts.index_build import main as index_build
from hive.serve import dbobjects, records, resolver
from hive.serve.config import Settings
from hive.serve.mcp_app import build_mcp
from hive.store.cli import main as hive_store

FIXTURES = Path(__file__).parents[1] / "serve" / "fixtures"
TABLE_DDL = "CREATE TABLE WIDGET_REGISTRY (SERIAL_NO VARCHAR2(30), GEAR_ID NUMBER);\n"
MANIFEST = "schema: 1\nfolders:\n  concepts: concepts\n  clients: clients\n  records: sources\n"


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*")
            if p.is_file()}


@pytest.fixture
def store(tmp_path, monkeypatch) -> Path:
    folder = tmp_path / "store"
    folder.mkdir()
    monkeypatch.setenv("CORPUS_STORE_DIR", str(folder))
    ddl = tmp_path / "ddl/Oracle/DBScripts/Product/REGISTRY.sql"
    ddl.parent.mkdir(parents=True)
    ddl.write_text(TABLE_DDL, encoding="utf-8")
    assert dbparse(["--src", str(tmp_path / "ddl"), "--product", "widget"]) == 0
    # Records are copied out of job folders into these two places, as the reference describes.
    shutil.copytree(FIXTURES / "records/shared", folder / "data/records")
    shutil.copytree(FIXTURES / "records/clients", folder / "data/clients")
    (folder / "data/ingest-runs/job").mkdir(parents=True)
    (folder / "data/ingest-runs/job/ledger.jsonl").write_text('{"path": "a.csv"}\n')
    return folder


@pytest.fixture
def cards(tmp_path) -> Path:
    folder = tmp_path / "cards"
    shutil.copytree(FIXTURES / "corpus/concepts", folder / "concepts")
    shutil.copytree(FIXTURES / "corpus/clients", folder / "clients")
    return folder


def _snapshot(capsys) -> dict:
    capsys.readouterr()
    assert hive_store(["build"]) == 0
    return json.loads(capsys.readouterr().out)


def _build(cards: Path, taken: str, corpus: Path, out: Path) -> int:
    return index_build(["--cards", str(cards), "--snapshot", taken, "--corpus", str(corpus),
                        "--out", str(out)])


def _ids(corpus: Path, out: Path, records_dir: str, tool: str, **arguments) -> str:
    mcp = build_mcp(Settings(
        _env_file=None, tool_profile="retrieval", typesafe_api_key="", skills_dir="",
        assets_dir="", concepts_dir=str(corpus / "concepts"),
        clients_dir=str(corpus / "clients"), records_dir=str(corpus / records_dir),
        index_path=str(out)), None)
    return " ".join(block.text for block in anyio.run(mcp.call_tool, tool, arguments).content)


def test_the_index_and_the_server_read_cards_and_snapshot_as_one_corpus(
        store, cards, tmp_path, monkeypatch, capsys):
    taken = _snapshot(capsys)
    corpus, out = tmp_path / "corpus", tmp_path / "corpus.sqlite"
    assert _build(cards, taken["snapshot"], corpus, out) == 0
    said = capsys.readouterr().out
    assert taken["digest"] in said and taken["snapshot"] in said

    reviewed, generated = _tree(cards), _tree(store / "data")
    generated.pop("ingest-runs/job/ledger.jsonl")
    assert _tree(corpus) == {**reviewed, **generated}

    def refuse(*_args, **_kwargs):
        raise AssertionError("searched the folders instead of the index")

    monkeypatch.setattr(resolver, "load_index", refuse)
    monkeypatch.setattr(dbobjects, "_index_for", refuse)
    monkeypatch.setattr(records, "_index_for", refuse)
    found = _ids(corpus, out, "records", "find_db_objects", query="WIDGET_REGISTRY")
    assert "widget/db/tables/WIDGET_REGISTRY" in found
    assert "widget/calibration-routine" in _ids(corpus, out, "records", "find_concepts",
                                                query="calibration")
    assert "alpha/doc/widget-design" in _ids(corpus, out, "records", "find_records",
                                             query="sprocket", client="alpha")


def test_the_corpus_keeps_the_folders_that_its_manifest_names(store, cards, tmp_path, capsys,
                                                              monkeypatch):
    (cards / "corpus-manifest.yaml").write_text(MANIFEST, encoding="utf-8")
    taken = _snapshot(capsys)
    corpus, out = tmp_path / "corpus", tmp_path / "corpus.sqlite"
    # By its path, a snapshot needs no store setting.
    monkeypatch.delenv("CORPUS_STORE_DIR")
    assert _build(cards, str(store / "snapshots" / taken["snapshot"]), corpus, out) == 0
    assert (corpus / "corpus-manifest.yaml").read_text(encoding="utf-8") == MANIFEST
    assert _tree(corpus / "sources") == _tree(store / "data/records")
    assert not (corpus / "records").exists()
    found = _ids(corpus, out, "sources", "find_records", query="sprocket")
    assert "widget/doc/handbook" in found


def _other_bytes(store, cards, corpus):
    # The same database card, once in the cards folder and once in the snapshot, differing.
    card = cards / "concepts/widget/db/tables/WIDGET_REGISTRY.md"
    card.parent.mkdir(parents=True)
    card.write_text("An older card.\n", encoding="utf-8")


def _used_corpus(store, cards, corpus):
    (corpus / "concepts").mkdir(parents=True)
    (corpus / "concepts/removed-since.md").write_text("old", encoding="utf-8")


def _wrong_cards_folder(store, cards, corpus):
    shutil.rmtree(cards / "concepts")


def _linked_card(store, cards, corpus):
    (cards / "concepts/widget/linked.md").symlink_to(cards / "concepts/widget/assembly-process.md")


def _damaged_snapshot(store, cards, corpus):
    card = next((store / "snapshots").glob("*/concepts/widget/db/tables/WIDGET_REGISTRY.md"))
    card.chmod(0o600)
    card.write_text("damaged", encoding="utf-8")


def _linked_concepts_folder(store, cards, corpus):
    (cards / "concepts").rename(cards.parent / "elsewhere")
    (cards / "concepts").symlink_to(cards.parent / "elsewhere")


def _linked_manifest(store, cards, corpus):
    (cards.parent / "elsewhere.yaml").write_text(MANIFEST, encoding="utf-8")
    (cards / "corpus-manifest.yaml").symlink_to(cards.parent / "elsewhere.yaml")


def _linked_corpus(store, cards, corpus):
    (cards.parent / "elsewhere").mkdir()
    corpus.symlink_to(cards.parent / "elsewhere")


@pytest.mark.parametrize("damage, said", [
    (_other_bytes, "different content at 'concepts/widget/db/tables/WIDGET_REGISTRY.md'"),
    (_used_corpus, "is not an empty folder"),
    (_wrong_cards_folder, "holds no concepts/ folder"),
    (_linked_card, "is a link"),
    (_linked_concepts_folder, "concepts is a link or leads through one"),
    (_linked_manifest, "corpus-manifest.yaml is a link or leads through one"),
    (_linked_corpus, "is a link. Name a new folder"),
    (_damaged_snapshot, "does not match its checksums"),
])
def test_a_merge_that_cannot_be_done_writes_nothing(damage, said, store, cards, tmp_path, capsys):
    taken = _snapshot(capsys)["snapshot"]
    corpus = tmp_path / "corpus"
    damage(store, cards, corpus)
    before = sorted(tmp_path.rglob("*"))
    with pytest.raises(SystemExit) as stop:
        _build(cards, taken, corpus, tmp_path / "corpus.sqlite")
    assert said in str(stop.value)
    assert sorted(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("value, snapshot_name, said", [
    (None, "x", "CORPUS_STORE_DIR"),
    ("", "x", "CORPUS_STORE_DIR"),
    ("absent", "x", "CORPUS_STORE_DIR"),
    ("store", "x", "is no snapshot"),
    ("store", "", "is no snapshot"),
])
def test_a_snapshot_that_cannot_be_found_is_refused_by_name(
        value, snapshot_name, said, cards, tmp_path, monkeypatch):
    (tmp_path / "store").mkdir()
    if value is not None:
        monkeypatch.setenv("CORPUS_STORE_DIR", str(tmp_path / value) if value else value)
    with pytest.raises(SystemExit) as stop:
        _build(cards, snapshot_name, tmp_path / "corpus", tmp_path / "corpus.sqlite")
    assert said in str(stop.value)
    assert not (tmp_path / "corpus").exists() and not (tmp_path / "corpus.sqlite").exists()


@pytest.mark.parametrize("arguments", [
    ["--snapshot", "x"],
    ["--cards", "c", "--snapshot", "x", "--corpus", "o", "--concepts", "c"],
])
def test_the_merge_options_go_together_and_alone(arguments, tmp_path, capsys):
    with pytest.raises(SystemExit) as stop:
        index_build([*arguments, "--out", str(tmp_path / "corpus.sqlite")])
    assert stop.value.code == 2
    assert "--snapshot" in capsys.readouterr().err
