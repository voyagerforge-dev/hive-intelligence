"""One card that cannot be read costs the others nothing, and the operator is told which it is.

Intent, from the task that asked for it: one card with a broken YAML header no longer makes every
search of `hive serve` fail. Search leaves that card out, and the log and the health answer name it.
"""
from __future__ import annotations

import contextlib
import json
import logging
import threading
from pathlib import Path

import anyio
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from hive.serve import index_build, resolver, tools
from hive.serve.app import build_rest_router
from hive.serve.config import Settings
from hive.serve.mcp_app import build_mcp

KITE = ("---\ntitle: Repair a kite\ndescription: How to mend a torn sail\nproduct: kites\n"
        "links:\n- {to: kites/tape, kind: needs}\n- {to: kites/string, kind: needs}\n---\n\nLay it flat.\n")
STRING = "---\ntitle: Kite string\ndescription: Which string a kite needs\nproduct: kites\n---\n\nText.\n"
TAPE = "---\ntitle: Kite tape\ndescription: Tape for a kite sail\nproduct: kites\n---\n\nRipstop.\n"
# An unquoted colon in a title, which is how a person most easily breaks a header.
COLON = TAPE.replace("title: Kite tape", "title: Kite tape: the strong kind")
COLON_REASON = "mapping values are not allowed here (line 2)"
LEFT_OUT = "card {} is left out of search, because its header cannot be read: {}"


@pytest.fixture(autouse=True)
def _nothing_read_yet():
    resolver._INDEX_CACHE.clear()
    resolver._UNREADABLE_CARDS.clear()


@pytest.fixture
def corpus(tmp_path) -> Path:
    for name, text in {"concepts/kites/repair": KITE, "concepts/kites/string": STRING,
                       "concepts/kites/tape": COLON,
                       "clients/acme/memory/winch": "---\ntitle: Kite winch\nstatus: approved\n---\n\nText.\n",
                       }.items():
        path = tmp_path / f"{name}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return tmp_path


def _settings(corpus: Path, index: Path | str = "") -> Settings:
    return Settings(_env_file=None, tool_profile="retrieval", typesafe_api_key="", skills_dir="",
                    assets_dir="", records_dir="", concepts_dir=str(corpus / "concepts"),
                    clients_dir=str(corpus / "clients"), index_path=str(index))


def _rest(settings: Settings) -> TestClient:
    app = FastAPI()
    app.include_router(build_rest_router(settings))
    return TestClient(app)


def _ids(client: TestClient, query: str) -> set[str]:
    answer = client.get("/find_concepts", params={"q": query})
    assert answer.status_code == 200
    return {hit["id"] for hit in answer.json()}


def _named(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if "left out of search" in record.getMessage()]


@pytest.mark.parametrize("broken", [
    COLON.encode(),
    TAPE.replace("product: kites", "since: 2026-02-30").encode(),
    TAPE.replace("product: kites", "tags: 5").encode(),
    TAPE.replace("title: Kite tape", "title: 404").encode(),
    TAPE.replace("Ripstop", "caf\u00e9").encode("latin-1"),
], ids=["yaml", "impossible-date", "tags-number", "title-number", "not-utf-8"])
def test_every_search_answers_without_a_card_that_cannot_be_read(corpus, broken):
    (corpus / "concepts/kites/tape.md").write_bytes(broken)
    client = _rest(_settings(corpus))
    others = {"kites/repair", "kites/string"}
    assert _ids(client, "kite") == others
    assert {row["id"] for row in client.get("/concepts").json()} == others
    assert client.post("/resolve", json={"ids": ["kites/string"]}).status_code == 200
    assert client.get("/healthz").json() == {"ok": True, "unreadable_cards": ["kites/tape"]}


def test_a_client_search_answers_without_the_card(corpus):
    mcp = build_mcp(_settings(corpus), None)
    reply = anyio.run(mcp.call_tool, "find_concepts", {"query": "kite", "client": "acme"})
    assert {json.loads(block.text)["id"] for block in reply.content} == {
        "kites/repair", "kites/string", "clients/acme/memory/winch"}


def test_resolve_passes_over_a_link_to_the_card_and_returns_it_when_asked(corpus):
    client = _rest(_settings(corpus))
    linking = client.post("/resolve", json={"ids": ["kites/repair"]}).json()
    assert linking["card_ids"] == ["kites/repair", "kites/string"]
    asked = client.post("/resolve", json={"ids": ["kites/tape"]}).json()
    assert (asked["card_ids"], asked["bundle"]) == (["kites/tape"], COLON)
    assert client.get("/card/kites/tape").json()["markdown"] == COLON


def test_a_correction_of_something_that_is_no_id_stops_no_other_card(corpus):
    (corpus / "concepts/kites/tape.md").write_text(TAPE.replace(
        "product: kites", "type: correction\nstatus: approved\ncorrects: [kites/string]"))
    answer = _rest(_settings(corpus)).post("/resolve", json={"ids": ["kites/string"]})
    assert (answer.status_code, answer.json()["card_ids"]) == (200, ["kites/string"])


def test_log_and_health_name_the_card_until_it_is_repaired(corpus, caplog):
    client = _rest(_settings(corpus))
    with caplog.at_level(logging.WARNING):
        # Both doors read the shared cards, each into an index of its own.
        _ids(client, "kite")
        tools.find_concepts(corpus / "concepts", "kite", corpus / "clients", client="acme")
    assert _named(caplog) == [LEFT_OUT.format("kites/tape", COLON_REASON)]
    health = client.get("/healthz")
    assert (health.status_code, health.json()) == (200, {"ok": True, "unreadable_cards": ["kites/tape"]})

    (corpus / "concepts/kites/tape.md").write_text(TAPE)
    assert _ids(client, "ripstop") == {"kites/tape"}
    assert client.get("/healthz").json() == {"ok": True}


def test_two_reads_at_once_log_the_card_once(tmp_path, caplog, monkeypatch):
    """The index in memory and a prebuilt one can read the same cards at the same moment."""
    both_looked = threading.Barrier(2)

    class Held(dict):
        """Holds a reader until the other one has looked too, or cannot."""
        def get(self, *args):
            seen = super().get(*args)
            with contextlib.suppress(threading.BrokenBarrierError):
                both_looked.wait(timeout=0.5)
            return seen

    monkeypatch.setattr(resolver, "_UNREADABLE_CARDS", Held())
    card = resolver.UnreadableCard("kites/tape", None, COLON_REASON)
    readers = [threading.Thread(target=resolver.note_unreadable, args=(tmp_path, None, [card]))
               for _ in range(2)]
    with caplog.at_level(logging.WARNING):
        for reader in readers:
            reader.start()
        for reader in readers:
            reader.join()
    assert _named(caplog) == [LEFT_OUT.format("kites/tape", COLON_REASON)]


def test_health_counts_a_client_card_and_never_names_the_client(corpus, caplog):
    (corpus / "concepts/kites/tape.md").write_text(TAPE)
    (corpus / "clients/acme/memory/winch.md").write_text("---\ntitle: [\n---\n\nText.\n")
    client = _rest(_settings(corpus))
    with caplog.at_level(logging.WARNING):
        tools.find_concepts(corpus / "concepts", "kite", corpus / "clients", client="acme")
    assert client.get("/healthz").json() == {"ok": True, "unreadable_client_cards": 1}
    assert [line.split()[1] for line in _named(caplog)] == ["clients/acme/memory/winch"]


def test_a_search_index_is_built_and_served_without_the_card(corpus, tmp_path, caplog, monkeypatch):
    out = tmp_path / "corpus.sqlite"
    line = LEFT_OUT.format("kites/tape", COLON_REASON)
    with caplog.at_level(logging.WARNING):
        index_build.build(out, str(corpus / "concepts"), str(corpus / "clients"))
    assert _named(caplog) == [line]
    caplog.clear()

    def refuse(*_args):
        raise AssertionError("the index was not used")

    monkeypatch.setattr(resolver, "load_index", refuse)
    client = _rest(_settings(corpus, out))
    with caplog.at_level(logging.WARNING):
        assert _ids(client, "kite") == {"kites/repair", "kites/string"}
    assert _named(caplog) == [line]
    assert client.get("/healthz").json() == {"ok": True, "unreadable_cards": ["kites/tape"]}


def test_a_page_of_database_objects_lists_one_that_cannot_be_read_by_its_id(corpus):
    for name, text in {"spool": "---\ntitle: [\n---\n\nText.\n", "winch": "---\ntitle: WINCH\n---\n\nText.\n"}.items():
        path = corpus / f"concepts/kites/db/{name}.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(text)
    page = tools.list_cards(corpus / "concepts", kind="dbobject")["cards"]
    assert [(card["id"], card["title"]) for card in page] == [
        ("kites/db/spool", "kites/db/spool"), ("kites/db/winch", "WINCH")]
