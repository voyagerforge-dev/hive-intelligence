"""Exercise the Choice trust boundary over HTTP with invented responses, never a hosted model."""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hive.gen.facet_taxonomy import FacetDimension
from hive.gen.facets import read_facets
from hive.gen.scripts.facet_pass import process
from hive.gen.systemone import HttpSystemOne
from hive.serve.semantic import SemanticLayer, Verdict

OPTIONS = {"a": "alpha", "b": "beta", "none": "no match"}
TAXONOMY = [FacetDimension("topic", OPTIONS)]
CARD = "---\ntitle: Synthetic\ndescription: Invented example\n---\n\nBody\n"
VALID = {"type": "choice", "choice": "a",
         "probabilities": {"a": 0.8, "b": 0.1, "none": 0.1}, "confidence": 0.9}
INVALID = [
    pytest.param({**VALID, "type": "noul"}, id="wrong-type"),
    pytest.param({**VALID, "choice": "invented"}, id="unoffered-choice"),
    pytest.param({**VALID, "probabilities": {"a": 0.8, "invented": 0.1, "none": 0.1}},
                 id="unoffered-probability"),
    pytest.param({**VALID, "probabilities": {"a": 0.9, "none": 0.1}}, id="missing-option"),
    pytest.param({**VALID, "probabilities": {}}, id="empty-distribution"),
    pytest.param({**VALID, "probabilities": {"a": 0.8, "b": "bad", "none": 0.2}},
                 id="nonnumeric-probability"),
    pytest.param({**VALID, "probabilities": {"a": True, "b": False, "none": 0}},
                 id="boolean-probability"),
    pytest.param({**VALID, "probabilities": {"a": 0.8, "b": float("nan"), "none": 0.2}},
                 id="nan-probability"),
    pytest.param({**VALID, "probabilities": {"a": float("inf"), "b": 0, "none": 0}},
                 id="infinite-probability"),
    pytest.param({**VALID, "probabilities": {"a": 1.1, "b": -0.1, "none": 0}},
                 id="out-of-range"),
    pytest.param({**VALID, "probabilities": {"a": 0.9, "b": 0.9, "none": 0}},
                 id="unnormalized"),
    pytest.param({**VALID, "confidence": True}, id="boolean-confidence"),
    pytest.param({**VALID, "confidence": float("nan")}, id="nan-confidence"),
    pytest.param({**VALID, "confidence": float("inf")}, id="infinite-confidence"),
    pytest.param({**VALID, "confidence": 1.1}, id="out-of-range-confidence"),
    pytest.param({**VALID, "probabilities": {"a": 0.5, "b": 0.5, "none": 0}}, id="tie"),
    pytest.param({**VALID, "probabilities": {"a": 0.2, "b": 0.8, "none": 0}},
                 id="nonmaximum-choice"),
]


@pytest.fixture(scope="module")
def provider():
    response = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body = json.dumps(response["reply"](request["questions"])).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    client = HttpSystemOne("synthetic", base=f"http://127.0.0.1:{server.server_port}", retries=1)
    try:
        yield client, response
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def layer(client, taxonomy=TAXONOMY):
    return SemanticLayer(
        client, model="jev-1.13.0", taxonomy=taxonomy, relevance_floor=0.5,
        sufficiency_floor=0.5, confidence_floor=0.6, keyword_limit=40, max_candidates=60,
        cache_ttl_s=300, breaker_threshold=2, breaker_cooldown_s=30, batch_max_bytes=64000)


def exercise(provider, tmp_path, answer):
    client, response = provider
    response["reply"] = lambda questions: {"answers": {qid: answer for qid in questions}}
    path = tmp_path / "card.md"
    path.write_text(CARD)
    stamped, scanned = process(tmp_path, TAXONOMY, client, model="jev-1.13.0", confidence_floor=0.6)
    semantic = layer(client)
    result = {"stamped": stamped, "scanned": scanned,
              "facets": read_facets(path.read_text()).get("facets", {}),
              "routed": semantic.route_facets("synthetic query"),
              "verdict": semantic.judge_consequential("Synthetic advice?", OPTIONS, positive="a").value}
    print(json.dumps({"answer": answer, "result": result}))
    return result, path.read_text()


@pytest.mark.parametrize("answer", INVALID)
def test_invalid_or_ambiguous_choices_do_not_stamp_route_or_propose(provider, tmp_path, answer):
    result, persisted = exercise(provider, tmp_path, answer)
    assert result == {"stamped": 0, "scanned": 1, "facets": {}, "routed": {},
                      "verdict": Verdict.ABSTAIN.value}
    assert persisted == CARD


@pytest.mark.parametrize("answer,facets,verdict", [
    pytest.param(VALID, {"topic": "a"}, Verdict.PROPOSE, id="valid"),
    pytest.param({**VALID, "confidence": 0.3}, {}, Verdict.HOLD, id="low-confidence"),
    pytest.param({**VALID, "choice": "none",
                  "probabilities": {"a": 0.1, "b": 0.1, "none": 0.8}},
                 {}, Verdict.ABSTAIN, id="none"),
    pytest.param({**VALID, "choice": "b",
                  "probabilities": {"a": 0.1, "b": 0.8, "none": 0.1}},
                 {"topic": "b"}, Verdict.ABSTAIN, id="negative"),
])
def test_valid_choices_keep_existing_policy(provider, tmp_path, answer, facets, verdict):
    result, persisted = exercise(provider, tmp_path, answer)
    assert result == {"stamped": int(bool(facets)), "scanned": 1,
                      "facets": facets, "routed": facets, "verdict": verdict.value}
    if not facets:
        assert persisted == CARD
    else:
        assert persisted.endswith("Body\n")


@pytest.mark.parametrize("bad_answers", [None, [], "invalid"])
def test_invalid_answer_envelope_leaves_card_unchanged(provider, tmp_path, bad_answers):
    client, response = provider
    response["reply"] = lambda questions: {"answers": bad_answers}
    path = tmp_path / "card.md"
    path.write_text(CARD)
    assert process(tmp_path, TAXONOMY, client, model="jev-1.13.0", confidence_floor=0.6) == (0, 1)
    assert path.read_text() == CARD
    assert layer(client).route_facets("synthetic query") == {}


@pytest.mark.parametrize("probabilities", [{"a": 0.5, "b": 0.5, "none": 0},
                                           {"a": 0.2, "b": 0.8, "none": 0}])
def test_ambiguous_dimension_does_not_discard_independent_valid_dimension(
        provider, tmp_path, probabilities):
    client, response = provider
    response["reply"] = lambda questions: {"answers": {
        qid: {**VALID, "probabilities": probabilities} if qid == "topic" else VALID
        for qid in questions}}
    taxonomy = [*TAXONOMY, FacetDimension("other", OPTIONS)]
    path = tmp_path / "card.md"
    path.write_text(CARD)
    assert process(tmp_path, taxonomy, client, model="jev-1.13.0", confidence_floor=0.6) == (1, 1)
    persisted = read_facets(path.read_text())["facets"]
    routed = layer(client, taxonomy).route_facets("synthetic query")
    print(json.dumps({"ambiguous": probabilities, "persisted": persisted, "routed": routed}))
    assert persisted == {"other": "a"}
    assert routed == {"other": "a"}


def test_ambiguous_facets_do_not_poison_relevance_and_failed_reads_are_labelled(provider):
    client, response = provider
    response["reply"] = lambda questions: {"answers": {
        qid: {**VALID, "probabilities": {"a": 0.5, "b": 0.5, "none": 0}}
        if question["type"] == "choice" else {"type": "noul", "noul": 0.9}
        for qid, question in questions.items()}}
    semantic = layer(client)
    for _ in range(3):
        assert semantic.route_facets("synthetic query") == {}
    cards = [{"id": "synthetic", "title": "Invented", "description": "Example",
              "shareable": True}]
    ranked = semantic.select_relevant("synthetic query", cards)
    assert ranked.ranking == "jev"
    assert ranked.hits == cards
    response["reply"] = lambda questions: {"answers": {}}
    fallback = semantic.select_relevant("different synthetic query", cards)
    assert fallback.ranking == "deterministic_fallback"
    assert fallback.hits == cards
    assert fallback.reason == "system one call failed"
    print(json.dumps({"after_ambiguous_facets": ranked._asdict(),
                      "after_failed_relevance": fallback._asdict()}))
