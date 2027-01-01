"""The search index that `hive index build` writes and `hive serve` reads with INDEX_PATH.

Intent, from the task that asked for it: a deterministic offline build of one read-only SQLite
file over cards, database objects and records; hive-serve queries it read-only with a fallback;
client filtering and every refusal stay as the retrieval scope contract says.

The corpus is the synthetic one of the card and record fixtures, with database objects and two
cards that cite records added.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import anyio
import pytest

from hive.gen.scripts import index_build as build_command
from hive.serve import dbobjects, index_build, records, resolver, search_index
from hive.serve.app import build_rest_router
from hive.serve.config import Settings
from hive.serve.mcp_app import build_mcp

FIXTURES = Path(__file__).parent / "fixtures"
DESIGN = "alpha/doc/widget-design"
SPROCKET_ROW = f"{DESIGN}@v1.10#t1.r1"

OBJECTS = [
    {"id": "widget/db/core/WIDGET_REGISTRY_1a2b3c4d~5e6f70", "kind": "table", "module": "CORE",
     "product": "widget", "title": "WIDGET_REGISTRY",
     "description": "Registry of assembled widgets, one row per serial number.",
     "tags": ["serialised"]},
    {"id": "widget/db/core/SerialTracking_0a0b0c0d~010203", "kind": "package", "module": "CORE",
     "product": "widget", "title": "SerialTracking",
     "description": "Allocates a serial to each widget."},
    {"id": "widget/db/ship/SHIP_ALLOCATION_11223344~556677", "kind": "table", "module": "SHIP",
     "product": "widget", "title": "SHIP_ALLOCATION", "description": "Stock allocated to loads."},
]

CLIENTS_ASKED = (None, "alpha", "beta", "nobody", "../clients/alpha")
QUERIES = ("calibration tolerance", "widget assembly", "WIDGET_REGISTRY serial", "alloc",
           "sprocket queue", "WID_SPROCKET_QUEUE", "StoreSprocketBatch", "CALIBRATION_WINDOW",
           "gadget buffer", "paint jobs broker", "what is the",
           # Only the body of a card holds these words.
           "framing fitting", "nearest free station")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _card(path: Path, title: str, body: str, *extra: str) -> None:
    _write(path, "\n".join(["---", f"title: {title}", f"description: {title}.", "product: widget",
                            *extra, "---", "", body, ""]))


def _corpus(root: Path) -> dict[str, Path]:
    concepts, clients, shared = root / "concepts", root / "clients", root / "records"
    shutil.copytree(FIXTURES / "corpus" / "concepts", concepts)
    shutil.copytree(FIXTURES / "corpus" / "clients", clients)
    shutil.copytree(FIXTURES / "records" / "clients", clients, dirs_exist_ok=True)
    shutil.copytree(FIXTURES / "records" / "shared", shared)
    _write(concepts / "widget" / "db" / "manifest.jsonl",
           "".join(json.dumps(row) + "\n" for row in OBJECTS))
    handbook = shared / "widget" / "documents" / "handbook" / "v1" / "text.md"
    handbook.write_text(handbook.read_text().replace(
        "before the first sprocket run.",
        "before the first sprocket run. Set CALIBRATION_WINDOW first."))
    _card(concepts / "widget" / "sprocket-store.md", "Sprocket store", "Where batches wait.",
          "type: concept",
          f"sources: [{DESIGN}@v1.10, widget/doc/handbook@v1]")
    _card(clients / "alpha" / "memory" / "sprocket-note.md", "Sprocket note", "Night shift.",
          "status: approved", f"sources: [{DESIGN}]")
    return {"concepts": concepts, "clients": clients, "records": shared}


@pytest.fixture(autouse=True)
def _fresh_caches(monkeypatch):
    # Every search stats the record files, so that a test sees its own edit at once.
    monkeypatch.setattr(records, "DEFAULT_STAT_TTL_SECONDS", 0.0)
    for clear in (resolver._INDEX_CACHE.clear, records.clear_cache, dbobjects.clear_cache):
        clear()
    yield


@pytest.fixture
def corpus(tmp_path) -> dict[str, Path]:
    return _corpus(tmp_path)


def _build(corpus: dict[str, Path], out: Path) -> Path:
    index_build.build(out, str(corpus["concepts"]), str(corpus["clients"]), str(corpus["records"]))
    return out


def _settings(corpus: dict[str, Path], index: Path | str = "") -> Settings:
    return Settings(_env_file=None, tool_profile="retrieval", typesafe_api_key="", skills_dir="",
                    assets_dir="", concepts_dir=str(corpus["concepts"]),
                    clients_dir=str(corpus["clients"]), records_dir=str(corpus["records"]),
                    index_path=str(index))


def _call(mcp, tool: str, **arguments) -> list[str]:
    reply = anyio.run(mcp.call_tool, tool, {k: v for k, v in arguments.items() if v is not None})
    return [block.text for block in reply.content]


def _answers(mcp) -> dict[str, list[str]]:
    """What every retrieval tool that the index serves replies, by call."""
    calls: list[tuple[str, dict]] = []
    for client in CLIENTS_ASKED:
        calls.append(("list_concepts", {"client": client}))
        calls.append(("resolve", {"ids": ["widget/calibration-routine", "widget/sprocket-store"],
                                  "client": client}))
        for query in QUERIES:
            calls.append(("find_concepts", {"query": query, "client": client}))
            calls.append(("find_records", {"query": query, "client": client, "limit": 100}))
    calls += [("list_concepts", {"product": "gadget"}),
              ("find_concepts", {"query": "routing calibration", "product": "gadget",
                                 "client": "beta"}),
              ("find_concepts", {"query": "calibration", "client": "alpha", "as_of": "2026-01-01"})]
    for query in QUERIES:
        for kind, module in ((None, None), ("table", None), (None, "CORE"), ("package", "SHIP")):
            calls.append(("find_db_objects", {"query": query, "kind": kind, "module": module}))
    for narrowed in ({"kind": "mapping"}, {"kind": "doc"}, {"kind": "diagram"},
                     {"record": DESIGN}, {"card_id": "widget/sprocket-store"},
                     {"card_id": "clients/alpha/memory/sprocket-note"}):
        calls.append(("find_records", {"query": "sprocket paint gloss WID_SPROCKET_QUEUE",
                                       "client": "alpha", "limit": 100, **narrowed}))
    return {f"{tool} {arguments}": _call(mcp, tool, **arguments) for tool, arguments in calls}


def _without_folder_search(monkeypatch) -> None:
    """Make every path that searches the folders fail, so that an answer comes from the index."""
    def refuse(*args, **kwargs):
        raise AssertionError("searched the folders instead of the index")

    monkeypatch.setattr(resolver, "load_index", refuse)
    monkeypatch.setattr(dbobjects, "_index_for", refuse)
    monkeypatch.setattr(records, "_index_for", refuse)
    monkeypatch.setattr(records, "_cited_record_exact_ids", refuse)


def _ids(reply: list[str]) -> list[str]:
    # A reply with no hits is one block that holds the empty list.
    return [hit["id"] for block in reply if (hit := json.loads(block)) != []]


def test_the_index_answers_every_search_as_the_folders_do(corpus, tmp_path, monkeypatch, caplog):
    expected = _answers(build_mcp(_settings(corpus), None))

    index = _build(corpus, tmp_path / "corpus.sqlite")
    indexed = build_mcp(_settings(corpus, index), None)
    _without_folder_search(monkeypatch)
    with caplog.at_level(logging.WARNING, logger=search_index.logger.name):
        found = _answers(indexed)

    for call, reply in expected.items():
        assert found[call] == reply, call
    assert not caplog.records
    # Not vacuous: the searches that the corpus can answer do answer.
    assert _ids(found["find_records {'query': 'WID_SPROCKET_QUEUE', 'client': 'alpha', "
                      "'limit': 100}"])[0] == SPROCKET_ROW
    assert _ids(found["find_db_objects {'query': 'alloc', 'kind': None, 'module': None}"])[0] == (
        "widget/db/ship/SHIP_ALLOCATION_11223344~556677")


def test_a_client_is_seen_only_in_its_own_context(corpus, tmp_path, monkeypatch):
    indexed = build_mcp(_settings(corpus, _build(corpus, tmp_path / "corpus.sqlite")), None)
    _without_folder_search(monkeypatch)
    words = "sprocket gear widget paint broker gloss calibrate calibration gadget routing"

    seen = {client: ({hit.split("/")[1] for hit in _ids(_call(
                          indexed, "find_concepts", query=words, client=client, limit=100))
                      if hit.startswith("clients/")},
                     {json.loads(block)["record"] for block in _call(
                          indexed, "find_records", query=words, client=client, limit=100)})
            for client in CLIENTS_ASKED}

    shared = {"widget/doc/handbook"}
    assert seen == {
        None: (set(), shared),
        "alpha": ({"alpha"}, shared | {DESIGN, "alpha/mapping/colour-widget",
                                       "alpha/diagram/paint-flow"}),
        "beta": ({"beta"}, shared | {"beta/doc/gadget-design"}),
        "nobody": (set(), shared),
        "../clients/alpha": (set(), shared),
    }
    # A client record's identifier reaches that client's card, and no shared card.
    own = _ids(_call(indexed, "find_concepts", query="WID_GEAR_QUEUE", client="alpha"))
    assert own == ["clients/alpha/memory/sprocket-note"]
    assert _ids(_call(indexed, "find_concepts", query="WID_GEAR_QUEUE")) == []


def test_the_rest_door_reads_the_same_index(corpus, tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    def answers(settings) -> list:
        app = FastAPI()
        app.include_router(build_rest_router(settings))
        client = TestClient(app)
        return [client.get("/concepts").json(),
                client.get("/find_concepts", params={"q": "CALIBRATION_WINDOW"}).json(),
                client.post("/resolve", json={"ids": ["widget/calibration-routine"]}).json()]

    expected = answers(_settings(corpus))
    index = _build(corpus, tmp_path / "corpus.sqlite")
    _without_folder_search(monkeypatch)

    assert answers(_settings(corpus, index)) == expected
    # Only the record that this card cites holds the identifier.
    assert "widget/sprocket-store" in [hit["id"] for hit in expected[1]]


# -- a folder that changed after the build ------------------------------------------------------

def _edit_card_in_place(corpus):
    """The same size, so only its content says that it changed."""
    path = corpus["concepts"] / "widget" / "assembly-process.md"
    path.write_text(path.read_text().replace("framing", "bracing"))


def _add_card(corpus):
    _card(corpus["concepts"] / "widget" / "bracing.md", "Bracing jig", "A bracing jig.",
          "type: concept")


def _remove_client_card(corpus):
    (corpus["clients"] / "alpha" / "memory" / "calibration-override.md").unlink()


def _edit_record_row(corpus):
    rows = (corpus["clients"] / "alpha" / "documents" / "widget-design" / "v1.10" / "rows.jsonl")
    rows.write_text(rows.read_text().replace("WID_GEAR_QUEUE", "WID_COGS_QUEUE"))


def _add_record_version(corpus):
    versions = corpus["records"] / "widget" / "documents" / "handbook"
    shutil.copytree(versions / "v1", versions / "v2")
    for name in ("record.yaml", "rows.jsonl", "ledger.jsonl", "text.md"):
        path = versions / "v2" / name
        path.write_text(path.read_text().replace("@v1", "@v2").replace("version: v1", "version: v2")
                        .replace("sprocket run", "flywheel run"))


def _remove_client_records(corpus):
    shutil.rmtree(corpus["clients"] / "beta" / "documents")


def _edit_object(corpus):
    manifest = corpus["concepts"] / "widget" / "db" / "manifest.jsonl"
    manifest.write_text(manifest.read_text().replace("SHIP_ALLOCATION", "SHIP_RESERVATION"))


CHANGES = {
    "card edited": (_edit_card_in_place, "find_concepts", {"query": "bracing"}),
    "card added": (_add_card, "find_concepts", {"query": "bracing"}),
    "client card removed": (_remove_client_card, "find_concepts",
                            {"query": "tighter tolerance", "client": "alpha"}),
    "record row edited": (_edit_record_row, "find_records",
                          {"query": "WID_COGS_QUEUE", "client": "alpha"}),
    "record version added": (_add_record_version, "find_records", {"query": "flywheel"}),
    "client records removed": (_remove_client_records, "find_records",
                               {"query": "gadget", "client": "beta"}),
    "database object edited": (_edit_object, "find_db_objects", {"query": "reservation"}),
}


@pytest.mark.parametrize("change", CHANGES)
def test_a_changed_folder_is_searched_itself_until_the_next_build(
        change, corpus, tmp_path, monkeypatch, caplog):
    edit, tool, arguments = CHANGES[change]
    index = _build(corpus, tmp_path / "corpus.sqlite")
    indexed = build_mcp(_settings(corpus, index), None)
    before = _call(indexed, tool, **arguments)
    edit(corpus)
    expected = _call(build_mcp(_settings(corpus), None), tool, **arguments)
    assert expected != before, "the change does not show in this search"

    with caplog.at_level(logging.WARNING, logger=search_index.logger.name):
        assert _call(indexed, tool, **arguments) == expected
    assert "Searching the folders" in caplog.text

    _build(corpus, index)
    _without_folder_search(monkeypatch)
    assert _call(indexed, tool, **arguments) == expected


def test_a_version_that_the_build_did_not_index_is_searched_in_the_folders(
        corpus, tmp_path, caplog):
    """A second shared folder holds an older version. The build does not index it, and it is the
    newest once the first folder is gone."""
    older = corpus["records"] / "gadget" / "documents" / "handbook" / "v0"
    shutil.copytree(corpus["records"] / "widget" / "documents" / "handbook" / "v1", older)
    for path in older.iterdir():
        path.write_text(path.read_text().replace("@v1", "@v0")
                        .replace("version: v1", "version: v0"))
    # Another shared record stays indexed, so that only the guard can send this search to the
    # folders. Alone, the unindexed version's -1 would be the whole entry count, and len() raising
    # on it sends the search there too.
    other = corpus["records"] / "paint" / "documents" / "notes" / "v1"
    shutil.copytree(corpus["records"] / "widget" / "documents" / "handbook" / "v1", other)
    for path in other.iterdir():
        path.write_text(path.read_text().replace("widget/doc/handbook", "paint/doc/notes")
                        .replace("Calibrat", "Mix").replace("calibrat", "mix")
                        .replace("CALIBRATION_WINDOW", "MIXER_SPEED"))
    indexed = build_mcp(_settings(corpus, _build(corpus, tmp_path / "corpus.sqlite")), None)
    shutil.rmtree(corpus["records"] / "widget")
    expected = _call(build_mcp(_settings(corpus), None), "find_records", query="calibrate")
    assert _ids(expected) == ["widget/doc/handbook@v0#calibration"]

    with caplog.at_level(logging.WARNING, logger=search_index.logger.name):
        assert _call(indexed, "find_records", query="calibrate") == expected
    assert "Searching the folders" in caplog.text


def test_a_deleted_index_is_replaced_by_the_next_build(corpus, tmp_path, monkeypatch, caplog):
    index = _build(corpus, tmp_path / "corpus.sqlite")
    indexed = build_mcp(_settings(corpus, index), None)
    expected = _call(indexed, "find_db_objects", query="alloc")

    with caplog.at_level(logging.INFO, logger=search_index.logger.name):
        index.unlink()
        assert _call(indexed, "find_db_objects", query="alloc") == expected
        assert "Searching the folders" in caplog.text
        _build(corpus, index)
        _without_folder_search(monkeypatch)
        assert _call(indexed, "find_db_objects", query="alloc") == expected
    assert "is used again" in caplog.text


def test_the_startup_check_leaves_client_records_to_the_first_search_of_that_client(
        corpus, tmp_path, caplog):
    index = search_index.require_index(str(_build(corpus, tmp_path / "corpus.sqlite")))
    _edit_record_row(corpus)

    with caplog.at_level(logging.WARNING, logger=search_index.logger.name):
        stale = index.verify(*(str(corpus[name]) for name in ("concepts", "clients", "records")))

    # The edited record is a client's, so the startup check has not looked at it.
    assert stale == set()
    assert not caplog.records


def _garbage(index: Path, monkeypatch) -> None:
    index.write_bytes(b"not a database " * 500)


def _truncated(index: Path, monkeypatch) -> None:
    index.write_bytes(index.read_bytes()[: index.stat().st_size // 2])


def _other_engine(index: Path, monkeypatch) -> None:
    monkeypatch.setattr(search_index, "engine_fingerprint", lambda: "another build of Hive")


@pytest.mark.parametrize("damage, reason", [
    (_garbage, "file is not a database"),
    (_truncated, "malformed"),
    (_other_engine, "another version of Hive built it"),
])
def test_an_index_that_cannot_be_read_leaves_the_folders_searched(
        damage, reason, corpus, tmp_path, monkeypatch, caplog):
    expected = _answers(build_mcp(_settings(corpus), None))
    index = _build(corpus, tmp_path / "corpus.sqlite")
    damage(index, monkeypatch)

    with caplog.at_level(logging.WARNING, logger=search_index.logger.name):
        assert _answers(build_mcp(_settings(corpus, index), None)) == expected
    said = [record.getMessage() for record in caplog.records
            if record.name == search_index.logger.name]
    assert any(reason in message for message in said), said


# -- the file -----------------------------------------------------------------------------------

def test_serving_leaves_the_index_and_its_folder_as_they_are(corpus, tmp_path, monkeypatch):
    folder = tmp_path / "published"
    folder.mkdir()
    index = _build(corpus, folder / "corpus.sqlite")
    built = index.read_bytes()
    index.chmod(stat.S_IRUSR)
    folder.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        indexed = build_mcp(_settings(corpus, index), None)
        _without_folder_search(monkeypatch)
        assert _ids(_call(indexed, "find_db_objects", query="alloc"))
        assert [path.name for path in folder.iterdir()] == ["corpus.sqlite"]
        assert index.read_bytes() == built
    finally:
        folder.chmod(stat.S_IRWXU)


def test_the_same_corpus_builds_the_same_bytes(corpus, tmp_path):
    """Another path, other file times, another order of every set, and no difference."""
    copy = tmp_path / "elsewhere" / "deeper"
    shutil.copytree(corpus["concepts"].parent, copy,
                    ignore=shutil.ignore_patterns("elsewhere"), copy_function=shutil.copyfile)
    for path in copy.rglob("*"):
        os.utime(path, (1_000_000, 1_000_000))
    digests = []
    for seed, root in (("1", corpus["concepts"].parent), ("2", copy)):
        out = tmp_path / f"{seed}.sqlite"
        subprocess.run(
            [sys.executable, "-m", "hive.cli", "index", "build", "--out", str(out),
             "--concepts", str(root / "concepts"), "--clients", str(root / "clients"),
             "--records", str(root / "records")],
            check=True, capture_output=True, env={**os.environ, "PYTHONHASHSEED": seed})
        digests.append(hashlib.sha256(out.read_bytes()).hexdigest())

    assert digests[0] == digests[1]


def test_the_build_reads_the_settings_of_the_server(corpus, tmp_path, monkeypatch, capsys):
    out = tmp_path / "corpus.sqlite"
    monkeypatch.setattr(build_command, "get_settings", lambda: _settings(corpus, out))

    assert build_command.main([]) == 0

    # 5 concept cards with the citing one, 1 correction and 4 client cards; see the fixtures.
    assert '"cards": 10, "database objects": 3' in capsys.readouterr().out
    assert out.is_file()


# -- refusals -----------------------------------------------------------------------------------

@pytest.mark.parametrize("argv, message", [
    (["--concepts", ""], "CONCEPTS_DIR is not set"),
    (["--concepts", "{missing}"], "CONCEPTS_DIR={missing} is not a directory"),
    (["--clients", "{missing}"], "CLIENTS_DIR={missing} is not a directory"),
    (["--records", "{empty}"], "RECORDS_DIR={empty} holds no record"),
    (["--records", "{missing}"], "RECORDS_DIR must name an existing directory or be empty"),
    (["--out", ""], "no output file: pass --out or set INDEX_PATH"),
    (["--out", "{missing}/corpus.sqlite"], "its folder does not exist"),
    (["--out", "{other}"], "is not a Hive search index; it is left alone"),
])
def test_a_build_that_cannot_be_done_is_refused_and_writes_nothing(
        argv, message, corpus, tmp_path, monkeypatch):
    (tmp_path / "empty").mkdir()
    (tmp_path / "other.db").write_bytes(b"someone's file")
    places = {"missing": tmp_path / "missing", "empty": tmp_path / "empty",
              "other": tmp_path / "other.db"}
    out = tmp_path / "corpus.sqlite"
    monkeypatch.setattr(build_command, "get_settings", lambda: _settings(corpus, out))
    before = sorted(tmp_path.iterdir())

    with pytest.raises(SystemExit) as refused:
        build_command.main([part.format(**places) for part in argv])

    assert message.format(**places) in str(refused.value)
    assert sorted(tmp_path.iterdir()) == before
    assert (tmp_path / "other.db").read_bytes() == b"someone's file"


def test_a_broken_record_fails_the_build_and_keeps_the_index_before(corpus, tmp_path):
    index = _build(corpus, tmp_path / "corpus.sqlite")
    built = index.read_bytes()
    (corpus["records"] / "widget" / "documents" / "handbook" / "v1" / "rows.jsonl").unlink()

    with pytest.raises(records.RecordError, match="rows.jsonl cannot be read as a record"):
        _build(corpus, index)

    assert index.read_bytes() == built
    assert sorted(path.name for path in tmp_path.glob("*corpus.sqlite*")) == ["corpus.sqlite"]


@pytest.mark.parametrize("door", [lambda s: build_mcp(s, None), build_rest_router])
def test_the_server_refuses_an_index_path_that_names_no_file(door, corpus, tmp_path):
    with pytest.raises(SystemExit, match="INDEX_PATH=.*missing.sqlite is not a file"):
        door(_settings(corpus, tmp_path / "missing.sqlite"))
