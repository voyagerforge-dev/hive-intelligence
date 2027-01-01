import json
import os

import httpx
import pytest
import yaml

from hive.serve import tools
from hive.serve.candidates import build_union
from hive.serve.resolver import load_index
from tests.serve.test_mcp_tool_safety import _http_server, _over_stdio, _payload, _settings_env
from tests.serve.test_semantic import FakeSystemOne, _layer, relevance


def card(root, cid="guide", *, body="Cover the finder with a felt sleeve.", **metadata):
    path = root / f"{cid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = {"title": "Observing guide", "description": "Instructions for night observations.",
              "product": "reference", **metadata}
    path.write_text("---\n" + yaml.safe_dump(fields) + "---\n" + body)
    return path


def test_body_question_through_rest_and_resolve(tmp_path):
    concepts = tmp_path / "concepts"
    card(concepts)
    env = _settings_env(CONCEPTS_DIR=str(concepts), CLIENTS_DIR="", TOOL_PROFILE="retrieval")
    with _http_server(tmp_path, env) as base:
        hits = httpx.get(f"{base}/find_concepts", params={"q": "felt sleeve"}).json()
        assert [r["id"] for r in hits] == ["guide"]
        assert set(hits[0]) == {"id", "title", "product", "description", "since", "until", "status"}
        bundle = httpx.post(f"{base}/resolve", json={"ids": [hits[0]["id"]]}).json()
        assert "felt sleeve" in bundle["bundle"]
        print(json.dumps({"transport": "REST", "query": "felt sleeve", "hits": hits,
                          "resolved": bundle["card_ids"], "answer": "felt sleeve"}))


def test_body_question_through_mcp_and_resolve(tmp_path):
    concepts = tmp_path / "concepts"
    card(concepts)
    env = _settings_env(CONCEPTS_DIR=str(concepts), CLIENTS_DIR="", TOOL_PROFILE="retrieval")

    async def scenario(session):
        hits = _payload(await session.call_tool("find_concepts", {"query": "felt sleeve"}))
        assert [r["id"] for r in hits] == ["guide"]
        result = _payload(await session.call_tool("resolve", {"ids": [hits[0]["id"]]}))
        assert "felt sleeve" in result["bundle"]
        print(json.dumps({"transport": "MCP", "query": "felt sleeve", "hits": hits,
                          "resolved": result["card_ids"], "answer": "felt sleeve"}))

    _over_stdio(tmp_path, env, scenario)


def test_body_search_explanations_and_cache_freshness(tmp_path):
    path = card(tmp_path)
    result = tools.find_concepts_with_reasons(tmp_path, "felt sleeve")
    assert result["reasons"]["guide"]["matched_words"] == ["felt", "sleeve"]
    before = path.stat()
    path.write_text(path.read_text().replace("felt", "silk"))
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))
    assert tools.find_concepts(tmp_path, "felt") == []
    assert tools.find_concepts(tmp_path, "silk")[0]["id"] == "guide"
    added = card(tmp_path, "extra", body="A velvet pouch protects the lens.")
    assert tools.find_concepts(tmp_path, "velvet")[0]["id"] == "extra"
    added.unlink()
    assert tools.find_concepts(tmp_path, "velvet") == []
    path.unlink()
    assert tools.find_concepts(tmp_path, "silk") == []


def test_body_search_ignores_frontmatter_provenance_and_handles_plain_markdown(tmp_path):
    card(tmp_path, sources=["unsearchablecitation"], internal_note="unsearchableannotation")
    (tmp_path / "plain.md").write_text("# A plain guide\nA wool lining protects glass.")
    assert tools.find_concepts(tmp_path, "unsearchablecitation unsearchableannotation") == []
    assert tools.find_concepts(tmp_path, "wool")[0]["id"] == "plain"
    assert tools.find_concepts(tmp_path, "observations")[0]["id"] == "guide"


def test_plain_markdown_thematic_breaks_do_not_discard_body_terms(tmp_path):
    (tmp_path / "plain.md").write_text("# A guide\nfirstword\n---\nmiddleword\n---\nlastword\n")
    for query in ("firstword", "middleword", "lastword"):
        assert [r["id"] for r in tools.find_concepts(tmp_path, query)] == ["plain"]


@pytest.mark.parametrize("client_tree", [False, True])
@pytest.mark.parametrize("opening", ["\ufeff---\n", "---  \n"])
def test_body_and_metadata_recognize_the_same_frontmatter(tmp_path, client_tree, opening):
    concepts, clients = tmp_path / "concepts", tmp_path / "clients"
    concepts.mkdir()
    root = clients if client_tree else concepts
    cid = "alpha/memory/guide" if client_tree else "guide"
    path = card(root, cid, sources=["unsearchablecitation"], internal_note="unsearchableannotation")
    path.write_text(opening + path.read_text()[4:])
    kwargs = {"clients_dir": clients, "client": "alpha"}
    hits = tools.find_concepts(concepts, "felt sleeve", **kwargs)
    assert [h["id"] for h in hits] == [f"clients/{cid}" if client_tree else cid]
    assert hits[0]["title"] == "Observing guide"
    assert tools.find_concepts(concepts, "unsearchablecitation unsearchableannotation", **kwargs) == []


@pytest.mark.parametrize("client_tree", [False, True])
def test_leading_thematic_break_does_not_hide_a_scalar_paragraph(tmp_path, client_tree):
    concepts, clients = tmp_path / "concepts", tmp_path / "clients"
    concepts.mkdir()
    root = clients if client_tree else concepts
    cid = "alpha/memory/plain" if client_tree else "plain"
    path = root / f"{cid}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\nfirstword middleword\n---\nlastword\n")
    for query in ("firstword", "middleword", "lastword"):
        hits = tools.find_concepts(concepts, query, clients_dir=clients, client="alpha")
        assert [h["id"] for h in hits] == [f"clients/{cid}" if client_tree else cid]


def test_common_metadata_word_cannot_be_outweighed_by_body_rarity(tmp_path):
    card(tmp_path, "setup", title="Setup", body="A guide to getting started.")
    for i in range(979):
        card(tmp_path, f"overview-{i}", title="Setup", body="Background text.")
    for i in range(20):
        card(tmp_path, f"body-{i}", title="Reference", body="setup")
    searches = {
        "ordinary": tools.find_concepts(tmp_path, "setup"),
        "explained": tools.find_concepts_with_reasons(tmp_path, "setup")["hits"],
        "union": build_union(load_index(tmp_path), "setup"),
    }
    print(json.dumps({"field_frequency_control": {
        name: next((i for i, hit in enumerate(hits, 1) if hit["id"] == "setup"), None)
        for name, hits in searches.items()}}))
    for name, hits in searches.items():
        ids = [h["id"] for h in hits]
        assert ids[0] == "setup", f"{name}: exact-title answer displaced by body-only matches"
        assert "setup" in ids[:20]


def test_body_repetition_cannot_displace_a_metadata_match(tmp_path):
    card(tmp_path, "gold", title="Finder sleeve", body="Put it away after use.")
    card(tmp_path, "noise", body="finder sleeve " * 10000)
    assert tools.find_concepts(tmp_path, "finder sleeve")[0]["id"] == "gold"
    once = tools.find_concepts(tmp_path, "finder sleeve")
    card(tmp_path, "noise", body="finder sleeve")
    assert tools.find_concepts(tmp_path, "finder sleeve") == once


def test_body_search_keeps_scope_lifecycle_and_product_filters(tmp_path):
    concepts, clients = tmp_path / "concepts", tmp_path / "clients"
    card(concepts)
    card(clients, "alpha/memory/current", since="2026-01-01", status="approved")
    card(clients, "alpha/issues/current", status="distilled")
    card(clients, "beta/memory/current", client="alpha", status="approved")
    for status in ("draft", "pending", "retired", "superseded"):
        card(clients, f"alpha/memory/{status}", status=status)
    card(clients, "alpha/memory/ended", until="2026-01-02", status="superseded")
    card(clients, "alpha/memory/future", since="2030-01-01")
    card(clients, "alpha/memory/bad-date", since="not-a-date")
    card(concepts, "correction", type="correction", status="approved")
    card(concepts, "reference/db/object", type="dbobject")
    card(concepts, "other", product="other")
    kwargs = {"clients_dir": clients, "product": "reference", "as_of": "2026-02-01"}
    shared = tools.find_concepts(concepts, "felt sleeve", **kwargs)
    assert [r["id"] for r in shared] == ["guide"]
    selected = tools.find_concepts(concepts, "felt sleeve", client="alpha", **kwargs)
    assert {r["id"] for r in selected} == {
        "guide", "clients/alpha/memory/current", "clients/alpha/issues/current"}
    before = [r["id"] for r in selected]
    for i in range(30):
        card(clients, f"beta/memory/extra-{i}", body="felt sleeve finder " * 100)
    assert [r["id"] for r in tools.find_concepts(concepts, "felt sleeve", client="alpha", **kwargs)] == before
    past = tools.find_concepts(concepts, "felt sleeve", clients_dir=clients,
                               product="reference", client="alpha", as_of="2026-01-01")
    assert "clients/alpha/memory/ended" in {r["id"] for r in past}


def test_body_candidates_keep_semantic_projection_private(tmp_path):
    concepts, clients = tmp_path / "concepts", tmp_path / "clients"
    card(concepts, shareable=True, body="A sleeve protects the syntheticbodymarker.")
    card(clients, "alpha/memory/note", title="Private synthetic note",
         description="syntheticprivatemetadata", body="A sleeve wraps the syntheticnotemarker.")
    union = build_union(load_index(concepts, clients), "sleeve", client="alpha")
    assert {r["id"] for r in union} == {"guide", "clients/alpha/memory/note"}
    transport = FakeSystemOne(relevance(lambda _: 0.8))
    result = tools.find_concepts(concepts, "sleeve", clients_dir=clients, client="alpha",
                                 semantic=_layer(transport))
    assert {r["id"] for r in result["hits"]} == {"guide", "clients/alpha/memory/note"}
    assert len(transport.calls) == 1
    assert len(transport.calls[0]["questions"]) == 1
    assert transport.request_bytes(0) > 0
    sent = transport.seen_text()
    assert "Observing guide" in sent
    assert "syntheticbodymarker" not in sent
    assert "syntheticnotemarker" not in sent
    assert "syntheticprivatemetadata" not in sent
    assert "_body_terms" not in sent


@pytest.mark.parametrize("query", ["", "???", "and the in", "nonexistentlexeme"])
def test_body_search_negative_queries(tmp_path, query):
    card(tmp_path)
    assert tools.find_concepts(tmp_path, query) == []
