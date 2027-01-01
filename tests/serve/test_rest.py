from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from hive.serve import resolver
from hive.serve.app import build_rest_router
from hive.serve.config import Settings

CARD = """---
title: Wave Replen
description: replen feeds waves
related: []
sources: [widgets.md]
---
Body.
"""


def _client(tmp_path):
    (tmp_path / "wave-replen.md").write_text(CARD)
    s = Settings(concepts_dir=str(tmp_path))
    app = FastAPI()
    app.include_router(build_rest_router(s))
    return TestClient(app)


def test_concepts_and_card(tmp_path):
    c = _client(tmp_path)
    assert c.get("/healthz").json() == {"ok": True}
    assert c.get("/concepts").json()[0]["id"] == "wave-replen"
    assert "Body." in c.get("/card/wave-replen").json()["markdown"]
    assert c.get("/card/nope").status_code == 404


def test_resolve(tmp_path):
    c = _client(tmp_path)
    r = c.post("/resolve", json={"ids": ["wave-replen"], "depth": 1}).json()
    assert r == {"card_ids": ["wave-replen"], "bundle": CARD, "dropped": [], "corrections": []}


def test_card_route_accepts_path_id_with_slash(tmp_path):
    sub = tmp_path / "gadgets"
    sub.mkdir()
    (sub / "omni-framework.md").write_text(
        "---\ntitle: Omni\ndescription: d\nrelated: []\nsources: []\n---\n\nOmni body.\n")
    s = Settings(concepts_dir=str(tmp_path))
    app = FastAPI()
    app.include_router(build_rest_router(s))
    c = TestClient(app)
    r = c.get("/card/gadgets/omni-framework")
    assert r.status_code == 200
    assert "Omni body." in r.json()["markdown"]
    assert r.json()["id"] == "gadgets/omni-framework"


def test_a_card_removed_after_it_was_read_is_still_given(tmp_path, monkeypatch):
    """The route read the file twice, and answered 200 with the not-found text in between."""
    client = _client(tmp_path)
    read = Path.read_text

    def read_then_remove(path, *args, **kwargs):
        text = read(path, *args, **kwargs)
        if path.name == "wave-replen.md":
            path.unlink()
        return text

    monkeypatch.setattr(Path, "read_text", read_then_remove)
    answer = client.get("/card/wave-replen")
    assert (answer.status_code, answer.json()["markdown"]) == (200, CARD)
    assert client.get("/card/wave-replen").status_code == 404


def test_a_card_removed_before_it_is_read_is_not_found(tmp_path, monkeypatch):
    client = _client(tmp_path)
    find = resolver.card_path

    def find_then_remove(*args):
        path = find(*args)
        path.unlink()
        return path

    monkeypatch.setattr(resolver, "card_path", find_then_remove)
    assert client.get("/card/wave-replen").status_code == 404


def test_find_concepts_route_serves_no_client_card_and_takes_no_client(tmp_path):
    """The REST door searches shared knowledge only, like `/concepts` and `/resolve`.

    MCP accepts caller-selected client context independently of ledger identity. REST's
    existing contract does not load the clients tree or accept client context.
    """
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    (concepts / "widgets").mkdir(parents=True)
    (concepts / "widgets" / "allocation-process.md").write_text(
        "---\ntitle: Allocation Process\ndescription: how allocation assigns inventory\n---\n\nbody\n")
    (clients / "alpha" / "memory").mkdir(parents=True)
    (clients / "alpha" / "memory" / "second-scan.md").write_text(
        "---\ntitle: Alpha second scan\ndescription: an extra allocation scan step\n"
        "type: memory\nstatus: approved\n---\n\nmem\n")
    s = Settings(concepts_dir=str(concepts), clients_dir=str(clients))
    app = FastAPI()
    app.include_router(build_rest_router(s))
    c = TestClient(app)

    hits = c.get("/find_concepts", params={"q": "allocation scan"}).json()
    assert [h["id"] for h in hits] == ["widgets/allocation-process"]
    # an unknown query parameter is ignored by FastAPI rather than scoping anything
    named = c.get("/find_concepts", params={"q": "allocation scan", "client": "alpha"}).json()
    assert named == hits


def test_find_concepts_route_labels_the_ranking_when_semantic_is_on(tmp_path):
    """An HTTP consumer, not only MCP, can tell a Jev ranking from the deterministic fallback:
    with the layer wired the route returns the labelled wrapper; keyless it stays a bare list."""
    from hive.serve.semantic import RANKING_JEV, SemanticLayer

    class _Fake:
        def ask(self, state, questions, *, model):
            # One request judges every candidate: one Noul per candidate, each carrying its
            # card in structured instructions, answered under the id it was asked by.
            return {"answers": {
                qid: {"type": "noul",
                      "noul": 0.95 if "gold" in q["instructions"]["card"].lower() else 0.1}
                for qid, q in questions.items()}, "usage": {}}

    concepts = tmp_path / "concepts"
    (concepts / "widgets").mkdir(parents=True)
    (concepts / "widgets" / "filler.md").write_text(
        "---\ntitle: Filler\ndescription: unrelated allocation wording\nshareable: true\n---\n\nb\n")
    (concepts / "widgets" / "gold.md").write_text(
        "---\ntitle: Gold\ndescription: the gold allocation answer\nshareable: true\n---\n\nb\n")
    s = Settings(concepts_dir=str(concepts), typesafe_api_key="k")
    app = FastAPI()
    app.include_router(build_rest_router(s, semantic=SemanticLayer.from_settings(s, client=_Fake())))
    c = TestClient(app)

    body = c.get("/find_concepts", params={"q": "allocation"}).json()
    assert body["ranking"] == RANKING_JEV                     # honest label reaches the HTTP client
    assert body["hits"][0]["id"] == "widgets/gold"           # Jev promoted the gold card
    assert {"id", "title", "product", "description"} <= body["hits"][0].keys()
    assert body["hits"][0]["since"] is None and body["hits"][0]["status"] is None
