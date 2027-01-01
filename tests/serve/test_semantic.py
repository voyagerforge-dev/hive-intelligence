"""The semantic layer's contract: OFF without a key; read path fails OPEN; consequential path
fails CLOSED; the circuit breaker bounds an outage; and - the property that matters most -
client-scoped and un-attested card text is NEVER handed to the transport."""
from __future__ import annotations

import json
import math

import pytest
import yaml

from hive.gen.systemone import SystemOnePermanent, SystemOneTransient, encode_request
from hive.serve import tools
from hive.serve.config import Settings
from hive.serve.semantic import (
    RANKING_FALLBACK,
    RANKING_JEV,
    RANKING_MODEL,
    SemanticLayer,
    Verdict,
    _parse_csv,
    default_shareable,
    is_client_scoped,
    project_card,
    project_query,
    reorder,
)


class FakeSystemOne:
    """Records every call so a test can assert what did (and did not) leave, and returns
    scripted answers or raises a scripted error."""

    def __init__(self, answers_fn=None, *, error=None):
        self.calls: list[dict] = []
        self._answers_fn = answers_fn
        self._error = error

    def ask(self, state, questions, *, model):
        self.calls.append({"state": state, "questions": questions, "model": model})
        if self._error is not None:
            raise self._error
        answers = self._answers_fn(state, questions) if self._answers_fn else {}
        return {"answers": answers, "usage": {"input_tokens": 7}}

    def seen_text(self) -> str:
        """Everything that would have left, state AND questions, as one string."""
        return json.dumps([{"state": c["state"], "questions": c["questions"]} for c in self.calls],
                          ensure_ascii=False)

    def request_bytes(self, i: int) -> int:
        """The size of request `i` on the wire: the body `HttpSystemOne` would send for it."""
        c = self.calls[i]
        return len(encode_request(c["state"], c["questions"], c["model"]))


def relevance(score):
    """An answers_fn that scores every relevance question in a request by `score(card_text)`,
    answering exactly the questions asked - the shape a well-behaved service returns."""
    def answers(state, questions):
        return {qid: {"type": "noul", "noul": score(q["instructions"]["card"])}
                for qid, q in questions.items()}
    return answers


def cards_sent(call) -> list[str]:
    """The projected card texts one request carried, in the order it carried them."""
    return [q["instructions"]["card"] for q in call["questions"].values()]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def _layer(client, *, taxonomy=None, clock=None, **over):
    kw = {"model": "jev-1.13.0", "taxonomy": taxonomy or [], "relevance_floor": 0.5,
          "sufficiency_floor": 0.5, "confidence_floor": 0.6, "keyword_limit": 40,
          "max_candidates": 60, "cache_ttl_s": 300.0, "breaker_threshold": 2,
          "breaker_cooldown_s": 30.0, "batch_max_bytes": 64_000}
    kw.update(over)
    return SemanticLayer(client, clock=clock or (lambda: 0.0), **kw)


def _shared(cid, title, desc):
    return {"id": cid, "title": title, "description": desc, "type": "concept", "shareable": True}


# --- projection: the privacy allowlist -------------------------------------------------

def test_project_card_refuses_client_scoped_even_if_marked_shareable():
    memory = {"id": "clients/acme/memory/m", "type": "memory", "title": "t",
              "description": "SECRET", "shareable": True}
    assert is_client_scoped(memory)
    assert project_card(memory) is None            # tier gate wins over any shareable claim


def test_project_card_refuses_unattested_shared_card():
    assert project_card({"id": "c", "type": "concept", "title": "t", "description": "d"}) is None


def test_project_card_shares_only_title_and_description():
    card = _shared("widgets/x", "Title", "Desc")
    card["body"] = "BODY-SECRET"
    projected = project_card(card)
    assert projected == "Title\nDesc"
    assert "BODY-SECRET" not in projected and "widgets/x" not in projected


def test_project_query_redacts_denylist():
    assert project_query("issue for AcmeCorp today", ["AcmeCorp"]) == "issue for [redacted] today"


# --- OFF by default --------------------------------------------------------------------

def test_from_settings_is_none_without_a_key():
    assert SemanticLayer.from_settings(Settings(concepts_dir="x", ledger_dsn="x")) is None


def test_from_settings_builds_layer_with_key_and_injected_client():
    s = Settings(concepts_dir="x", ledger_dsn="x", typesafe_api_key="k")
    layer = SemanticLayer.from_settings(s, client=FakeSystemOne())
    assert layer is not None and layer.enabled


# --- read path: fail OPEN --------------------------------------------------------------

def test_select_relevant_promotes_the_relevant_card():
    layer = _layer(FakeSystemOne(relevance(lambda card: 0.95 if "gold" in card else 0.05)))
    cands = [_shared("a", "Filler", "nothing"), _shared("b", "Gold", "the gold answer")]
    out = layer.select_relevant("q", cands)
    assert out.ranking == RANKING_MODEL            # labelled as a real model ranking
    assert out.hits[0]["id"] == "b"                # gold promoted above the keyword order


def test_select_relevant_fails_open_on_transient():
    client = FakeSystemOne(error=SystemOneTransient("429"))
    layer = _layer(client)
    cands = [_shared("a", "A", "x"), _shared("b", "B", "y")]
    out = layer.select_relevant("q", cands)
    assert [c["id"] for c in out.hits] == ["a", "b"]   # unchanged order
    assert out.ranking == RANKING_FALLBACK             # and honestly labelled a fallback


def test_breaker_opens_and_stops_calling_the_model():
    client = FakeSystemOne(error=SystemOneTransient("529"))
    clock = Clock()
    layer = _layer(client, clock=clock, breaker_threshold=2)
    cands = [_shared("a", "A", "x")]
    layer.select_relevant("q1", cands)             # failure 1 (breaker records)
    layer.select_relevant("q2", cands)             # failure 2 -> breaker opens
    calls_before = len(client.calls)
    layer.select_relevant("q3", cands)             # breaker open -> must NOT call the client
    assert len(client.calls) == calls_before
    # after cooldown a probe is allowed again
    clock.t += 31
    layer.select_relevant("q4", cands)
    assert len(client.calls) == calls_before + 1


def test_select_relevant_never_sends_client_scoped_text():
    client = FakeSystemOne(relevance(lambda card: 0.9))
    layer = _layer(client)
    cands = [_shared("a", "Shared", "public wording"),
             {"id": "clients/acme/memory/m", "type": "memory", "title": "Mem",
              "description": "CLIENT-SECRET-XYZ", "shareable": True}]
    out = layer.select_relevant("q", cands)
    assert {c["id"] for c in out.hits} == {"a", "clients/acme/memory/m"}  # nothing dropped (recall)
    assert "CLIENT-SECRET-XYZ" not in client.seen_text()                 # but its text never left


# --- consequential path: fail CLOSED ---------------------------------------------------

def _verdict_client(choice, confidence):
    def answers(state, questions):
        return {"verdict": {"type": "choice", "choice": choice,
                            "probabilities": {key: float(key == choice)
                                              for key in questions["verdict"]["criteria"]},
                            "confidence": confidence}}
    return FakeSystemOne(answers)


def _judge(layer):
    return layer.judge_consequential(
        "Should this be promoted?", {"yes": "promote it", "no": "do not"},
        positive="yes", cards=[_shared("c", "T", "D")])


def test_judge_proposes_when_confident_and_positive():
    assert _judge(_layer(_verdict_client("yes", 0.9))) is Verdict.PROPOSE


def test_judge_holds_when_positive_but_underconfident():
    assert _judge(_layer(_verdict_client("yes", 0.3))) is Verdict.HOLD


def test_judge_abstains_on_negative_choice():
    assert _judge(_layer(_verdict_client("no", 0.9))) is Verdict.ABSTAIN


def test_judge_abstains_on_transient_failure():
    assert _judge(_layer(FakeSystemOne(error=SystemOneTransient("529")))) is Verdict.ABSTAIN


def test_judge_abstains_on_permanent_failure():
    assert _judge(_layer(FakeSystemOne(error=SystemOnePermanent("401")))) is Verdict.ABSTAIN


def test_judge_abstains_and_sends_nothing_for_client_scoped_card():
    client = _verdict_client("yes", 0.99)
    layer = _layer(client)
    verdict = layer.judge_consequential(
        "Promote?", {"yes": "yes", "no": "no"}, positive="yes",
        cards=[{"id": "clients/acme/memory/m", "type": "memory", "title": "M",
                "description": "CLIENT-SECRET-XYZ", "shareable": True}])
    assert verdict is Verdict.ABSTAIN
    assert client.calls == []                        # never even attempted the call


# --- routing ---------------------------------------------------------------------------

def test_route_facets_returns_empty_without_taxonomy():
    assert _layer(FakeSystemOne()).route_facets("q") == {}


def test_route_facets_classifies_against_the_closed_taxonomy():
    from hive.gen.facet_taxonomy import FacetDimension

    def answers(state, questions):
        return {"topic": {"type": "choice", "choice": "rate-control",
                          "probabilities": {"rate-control": 0.9, "allocation": 0.05, "none": 0.05},
                          "confidence": 0.9}}
    taxonomy = [FacetDimension("topic", {"rate-control": "throttling", "allocation": "assigning"})]
    layer = _layer(FakeSystemOne(answers), taxonomy=taxonomy)
    assert layer.route_facets("how do I cap the rate") == {"topic": "rate-control"}


def test_route_facets_skips_low_confidence():
    from hive.gen.facet_taxonomy import FacetDimension

    def answers(state, questions):
        return {"topic": {"type": "choice", "choice": "rate-control",
                          "probabilities": {"rate-control": 0.9, "none": 0.1}, "confidence": 0.4}}
    taxonomy = [FacetDimension("topic", {"rate-control": "throttling"})]
    assert _layer(FakeSystemOne(answers), taxonomy=taxonomy).route_facets("q") == {}


def test_route_facets_asks_for_all_dimensions_in_one_call():
    from hive.gen.facet_taxonomy import FacetDimension

    def answers(state, questions):
        return {"topic": {"type": "choice", "choice": "rate-control",
                          "probabilities": {"rate-control": 0.9, "allocation": 0.05, "none": 0.05},
                          "confidence": 0.9},
                "severity": {"type": "choice", "choice": "high",
                              "probabilities": {"high": 0.9, "low": 0.05, "none": 0.05},
                              "confidence": 0.9}}
    taxonomy = [FacetDimension("topic", {"rate-control": "throttling",
                                         "allocation": "assigning"}),
                FacetDimension("severity", {"high": "critical", "low": "minor"})]
    fake = FakeSystemOne(answers)
    out = _layer(fake, taxonomy=taxonomy).route_facets("q")
    assert out == {"topic": "rate-control", "severity": "high"}
    assert len(fake.calls) == 1                         # one ask for every dimension
    assert set(fake.calls[0]["questions"]) == {"topic", "severity"}


# --- default shareable policy ----------------------------------------------------------

def test_default_shareable_requires_explicit_attestation():
    assert default_shareable({"shareable": True})
    assert not default_shareable({})
    assert not default_shareable({"shareable": "yes"})   # only the boolean True counts


# --- evidence sufficiency (J5) ---------------------------------------------------------

def _sufficiency_client(noul):
    def answers(state, questions):
        return {"ok": {"type": "noul", "noul": noul}}
    return FakeSystemOne(answers)


def test_sufficient_true_when_bundle_supports_answer():
    assert _layer(_sufficiency_client(0.9)).sufficient("q", [_shared("a", "T", "D")]) is True


def test_sufficient_false_when_bundle_does_not():
    assert _layer(_sufficiency_client(0.1)).sufficient("q", [_shared("a", "T", "D")]) is False


def test_sufficient_none_without_shareable_text():
    client = _sufficiency_client(0.9)
    # A client-scoped card yields no egress-eligible text -> cannot judge -> None (not False).
    out = _layer(client).sufficient("q", [{"id": "clients/a/memory/m", "type": "memory",
                                           "title": "M", "description": "SECRET", "shareable": True}])
    assert out is None
    assert client.calls == []                        # nothing sent


def test_sufficient_none_on_failure():
    assert _layer(FakeSystemOne(error=SystemOneTransient("529"))).sufficient(
        "q", [_shared("a", "T", "D")]) is None


# --- query denylist: configurable, and sanitised BEFORE egress -------------------------

def test_parse_csv_splits_trims_and_drops_empties():
    assert _parse_csv("AcmeCorp, Beta LLC ,, ") == ("AcmeCorp", "Beta LLC")
    assert _parse_csv("") == ()
    assert _parse_csv("  ") == ()


def test_query_denylist_is_plumbed_from_settings_and_redacts_before_egress():
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    s = Settings(concepts_dir="x", ledger_dsn="x", typesafe_api_key="k",
                 systemone_query_denylist="AcmeCorp, Beta LLC")
    layer = SemanticLayer.from_settings(s, client=fake)
    assert layer is not None
    layer.select_relevant("outage for AcmeCorp and Beta LLC", [_shared("a", "T", "public")])
    seen = fake.seen_text()
    assert "AcmeCorp" not in seen and "Beta LLC" not in seen   # sanitised before egress
    assert "[redacted]" in seen                                # and actually redacted, not dropped


def test_query_denylist_also_redacts_the_routing_query():
    from hive.gen.facet_taxonomy import FacetDimension
    fake = FakeSystemOne(lambda s, q: {"topic": {"type": "choice", "choice": "none",
                                               "probabilities": {"none": 0.9, "rate-control": 0.1},
                                               "confidence": 0.9}})
    taxonomy = [FacetDimension("topic", {"rate-control": "throttling"})]
    layer = _layer(fake, taxonomy=taxonomy, denylist=("AcmeCorp",))
    layer.route_facets("throttle limits for AcmeCorp")
    assert "AcmeCorp" not in fake.seen_text()                  # routing state is redacted too


# --- end to end: find_concepts driving a fake semantic layer over a real corpus --------

def _write_card(root, path, title, desc, body="body", **fm):
    p = root / f"{path}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\n" + yaml.safe_dump({"title": title, "description": desc, **fm},
                                          sort_keys=False) + f"---\n\n{body}\n")


def test_find_concepts_end_to_end_promotes_labels_and_never_egresses_client_text(tmp_path):
    """route -> union -> select -> shape -> label -> privacy, in one call through the tool."""
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    _write_card(concepts, "widgets/filler", "Filler", "unrelated allocation wording",
                product="widgets", shareable=True)
    _write_card(concepts, "widgets/gold", "Gold", "the gold allocation answer",
                product="widgets", shareable=True)
    _write_card(clients, "acme/memory/note", "Note", "allocation CLIENT-SECRET-XYZ",
                shareable=True, status="approved", since="2025-01-01")
    _write_card(clients, "acme/issues/incident", "Incident", "allocation CLIENT-SECRET-INCIDENT",
                shareable=True, status="approved", since="2025-01-02")
    _write_card(clients, "acme/memory/obsolete", "Obsolete", "allocation allocation allocation",
                status="superseded", since="2024-01-01", until="2025-01-01")
    _write_card(clients, "elm/issues/incident", "Incident", "allocation allocation allocation",
                status="approved", since="2024-01-01")

    layer = _layer(FakeSystemOne(relevance(lambda card: 0.95 if "gold" in card.lower() else 0.1)))

    out = tools.find_concepts(concepts, "allocation", clients_dir=clients, client="acme",
                              semantic=layer)
    # semantic path returns the labelled wrapper, not a bare list
    assert isinstance(out, dict) and set(out) == {"hits", "ranking", "reason"}
    assert out["ranking"] == RANKING_MODEL
    assert out["hits"][0]["id"] == "widgets/gold"                    # promoted above keyword order
    assert {"id", "title", "product", "description", "since", "status"} <= out["hits"][0].keys()
    assert [hit["id"] for hit in out["hits"] if hit["id"].startswith("clients/")] == [
        "clients/acme/issues/incident", "clients/acme/memory/note"]
    egressed = layer._client.seen_text()                            # what actually left
    assert "CLIENT-SECRET" not in egressed                          # neither project card egressed
    assert "clients/acme/memory/note" not in egressed              # nor the id path
    assert "the gold allocation answer" in egressed                # only shareable title+desc left


def test_find_concepts_keyless_still_returns_a_bare_list(tmp_path):
    _write_card(tmp_path, "widgets/a", "Alloc", "allocation wording", product="widgets")
    out = tools.find_concepts(tmp_path, "allocation")               # no semantic layer
    assert isinstance(out, list)                                    # keyless shape preserved
    assert out and out[0]["id"] == "widgets/a"


# --- the model-neutral contract: opaque ids, resolved ids, calibration posture ----------

def test_model_identifier_passes_through_opaque_without_an_allowlist():
    """A deliberately non-Jev model id is passed to the transport untouched: no name check,
    no prefix convention, no allowlist. It only needs an explicit calibration posture before
    it may steer a ranking."""
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    layer = _layer(fake, model="acme-typer-3", calibrated_models=("acme-typer-3",))
    layer.select_relevant("q", [_shared("a", "T", "public")])
    assert fake.calls[0]["model"] == "acme-typer-3"                # passed through exactly


def test_uncalibrated_model_degrades_without_ever_calling():
    """A model without a declared calibration posture must not steer anything: the read
    serves the labelled deterministic fallback naming the model, routing widens nothing,
    sufficiency is unknown, and the consequential path abstains - with zero egress."""
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    layer = _layer(fake, model="acme-typer-3")                      # no calibrated_models
    out = layer.select_relevant("q", [_shared("a", "T", "public")])
    assert out.ranking == RANKING_FALLBACK
    assert "acme-typer-3" in out.reason and "calibration posture" in out.reason
    assert fake.calls == []                                          # never even attempted
    assert layer.route_facets("q") == {}
    assert layer.sufficient("q", [_shared("a", "T", "D")]) is None
    verdict = layer.judge_consequential("Promote?", {"yes": "y", "no": "n"}, positive="yes",
                                        cards=[_shared("a", "T", "D")])
    assert verdict is Verdict.ABSTAIN


def test_calibrated_models_declaration_explicitly_postures_a_different_model():
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    layer = _layer(fake, model="acme-typer-3", calibrated_models=("acme-typer-3",))
    out = layer.select_relevant("q", [_shared("a", "T", "public")])
    assert out.ranking == RANKING_MODEL                             # declared -> may rank
    assert out.hits[0]["id"] == "a"


def test_alias_resolution_reports_requested_and_resolved_ids():
    """An alias resolving to a different versioned id is normal, not corruption: the ranking
    still applies and the reason names both the resolved id and the requested id."""
    class ResolvingFake:
        def __init__(self):
            self.calls = []

        def ask(self, state, questions, *, model):
            self.calls.append(model)
            return {"model": "jev-1.13.0", "answers": relevance(lambda card: 0.9)(state, questions),
                    "usage": {"input_tokens": 5}}

    resolving = ResolvingFake()
    layer = _layer(resolving, model="jev-latest", calibrated_models=("jev-latest",))
    out = layer.select_relevant("q", [_shared("a", "T", "public")])
    assert out.ranking == RANKING_MODEL                             # alias resolution is fine
    assert out.reason.startswith("model jev-1.13.0 (requested jev-latest)")
    assert resolving.calls == ["jev-latest"]                        # the requested id was sent


def test_ranking_reason_names_the_model_when_resolution_matches():
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    out = _layer(fake).select_relevant("q", [_shared("a", "T", "public")])
    assert out.ranking == RANKING_MODEL
    assert out.reason.startswith("model jev-1.13.0 ranked")


def test_malformed_response_degrades_instead_of_applying_partial_judgments():
    """A 200 that is not a valid response (missing `answers`) is a first-class failure: the
    read falls back to the deterministic union rather than applying a partial judgment."""
    class GarbageFake:
        def __init__(self):
            self.calls = 0

        def ask(self, state, questions, *, model):
            self.calls += 1
            return {"usage": {"input_tokens": 3}}                   # no answers key

    fake = GarbageFake()
    layer = _layer(fake)
    out = layer.select_relevant("q", [_shared("a", "T", "public")])
    assert out.ranking == RANKING_FALLBACK
    assert fake.calls == 1                                           # attempted once, degraded


def test_one_malformed_answer_degrades_the_whole_read():
    """Every candidate is judged in one response, so one malformed answer means the response
    cannot be trusted as a whole: the read falls back to the deterministic union rather than
    applying the well-shaped remainder as though it were a complete judgment."""
    def answers(state, questions):
        out = relevance(lambda card: 0.9)(state, questions)
        for qid, q in questions.items():
            if "bad" in q["instructions"]["card"]:
                out[qid] = {"type": "noul", "nope": 1}                # malformed Noul answer
        return out
    layer = _layer(FakeSystemOne(answers))
    cands = [_shared("other", "Other", "the bad one"), _shared("good", "Good", "the good answer")]
    out = layer.select_relevant("q", cands)
    assert out.ranking == RANKING_FALLBACK
    assert [c["id"] for c in out.hits] == ["other", "good"]         # union order, nothing dropped


def test_legacy_ranking_label_constant_aliases_the_wire_value():
    # The wire value `"jev"` predates the model-neutral rename and stays for compatibility;
    # the deprecated alias RANKING_JEV still names it.
    assert RANKING_MODEL == "jev" and RANKING_JEV == RANKING_MODEL


def test_from_settings_declares_calibrated_models_from_the_setting():
    s = Settings(concepts_dir="x", ledger_dsn="x", typesafe_api_key="k",
                 systemone_model="acme-typer-3", systemone_calibrated_models="acme-typer-3")
    layer = SemanticLayer.from_settings(s, client=FakeSystemOne())
    assert layer is not None
    assert layer._postured                                    # declaration is honored
    s2 = Settings(concepts_dir="x", ledger_dsn="x", typesafe_api_key="k",
                  systemone_model="acme-typer-3")
    layer2 = SemanticLayer.from_settings(s2, client=FakeSystemOne())
    assert layer2 is not None and not layer2._postured        # undeclared -> not postured


# --- batching: one request judges every eligible candidate ----------------------------------

def _many(n, prefix="card"):
    return [_shared(f"widgets/{prefix}-{i}", f"Title {i}", f"public description {i}")
            for i in range(n)]


def test_select_relevant_judges_every_eligible_candidate_in_one_request():
    """The per-candidate path made one sequential remote call per candidate - about 60 per
    query at the default union cap. The batch asks one Noul per candidate in one request."""
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    out = _layer(fake).select_relevant("q", _many(60))
    assert out.ranking == RANKING_MODEL
    assert len(fake.calls) == 1
    assert len(fake.calls[0]["questions"]) == 60
    assert "ranked 60 of 60" in out.reason


def test_batched_state_holds_only_the_query_and_each_question_one_card():
    """The vendor's pattern for one question about many candidates: the shared state is what
    every question is about (the query) and each question carries its own candidate, so no
    judgment reads the other candidates as distractors."""
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    cands = _many(3)
    _layer(fake).select_relevant("how do I cap the rate", cands)
    call = fake.calls[0]
    assert call["state"] == {"query": "how do I cap the rate"}
    assert cards_sent(call) == [project_card(c) for c in cands]      # union order, one card each
    for q in call["questions"].values():
        assert q["type"] == "noul" and set(q["instructions"]) == {"card", "question"}


def test_question_keys_are_opaque_positions_never_card_ids():
    """Question ids travel to the service too. They are positions, so no id path - which can
    name a product, a client or a topic - is ever part of a request."""
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    cands = _many(3)
    _layer(fake).select_relevant("q", cands)
    assert list(fake.calls[0]["questions"]) == ["c0", "c1", "c2"]
    for card in cands:
        assert card["id"] not in fake.seen_text()


def test_batches_are_bounded_by_the_byte_budget_and_keep_union_order():
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    cands = _many(40)
    out = _layer(fake, batch_max_bytes=3000).select_relevant("q", cands)
    assert out.ranking == RANKING_MODEL and "ranked 40 of 40" in out.reason
    assert len(fake.calls) > 1                                        # several bounded requests
    assert all(fake.request_bytes(i) <= 3000 for i in range(len(fake.calls)))
    sent = [text for call in fake.calls for text in cards_sent(call)]
    assert sent == [project_card(c) for c in cands]                  # each once, union order


def test_no_request_exceeds_its_budget_at_any_budget():
    """The packing estimate must bound the real payload from above. A sweep of budgets packs
    some requests to within a few bytes of their limit, which is where an undercount of the
    per-question overhead would show."""
    cands = [_shared(f"widgets/c{i}", f"T{i}" * (1 + i % 7), "d" * (i * 13 % 90))
             for i in range(30)]
    for budget in range(700, 4000, 7):
        fake = FakeSystemOne(relevance(lambda card: 0.9))
        _layer(fake, batch_max_bytes=budget).select_relevant("q", cands)
        assert all(fake.request_bytes(i) <= budget for i in range(len(fake.calls))), budget


def test_the_budget_is_spent_exactly_not_padded():
    """Packing is sized in the wire encoding itself, so a union whose single request fits the
    budget goes in that one request rather than being split by an inflated estimate."""
    from hive.serve.semantic import relevance_question
    cands = _many(40)
    questions = {f"c{i}": relevance_question(project_card(c)) for i, c in enumerate(cands)}
    exact = len(encode_request({"query": "q"}, questions, "jev-1.13.0"))
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    _layer(fake, batch_max_bytes=exact + 1).select_relevant("q", cands)
    assert len(fake.calls) == 1 and fake.request_bytes(0) == exact


def test_the_budget_stays_exact_on_non_ascii_requests():
    """Sizes are taken with the shared wire encoder, so non-ASCII cards are counted byte for
    byte as the encoder sends them: one request when it fits, and nothing packed over the
    budget an ASCII approximation would have undercounted."""
    from hive.serve.semantic import relevance_question
    cands = [_shared(f"widgets/c{i}", f"Tïtlé ✓ {i}", "déjà vu naïve") for i in range(40)]
    questions = {f"c{i}": relevance_question(project_card(c)) for i, c in enumerate(cands)}
    exact = len(encode_request({"query": "naïve ✓"}, questions, "jev-1.13.0"))
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    _layer(fake, batch_max_bytes=exact + 1).select_relevant("naïve ✓", cands)
    assert len(fake.calls) == 1 and fake.request_bytes(0) == exact
    for budget in (exact // 2, exact - 1):
        fake = FakeSystemOne(relevance(lambda card: 0.9))
        _layer(fake, batch_max_bytes=budget).select_relevant("naïve ✓", cands)
        assert all(fake.request_bytes(i) <= budget for i in range(len(fake.calls))), budget


def test_a_candidate_too_large_for_any_request_is_never_sent():
    """A card whose question alone exceeds the budget cannot be judged within it. It keeps its
    deterministic place, like an un-attested card, and the rest are still judged."""
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    huge = _shared("widgets/huge", "Huge", "x" * 5000)
    cands = [_shared("widgets/a", "A", "public"), huge, _shared("widgets/b", "B", "public")]
    out = _layer(fake, batch_max_bytes=2000).select_relevant("q", cands)
    assert "x" * 5000 not in fake.seen_text()
    assert out.ranking == RANKING_MODEL and "ranked 2 of 3" in out.reason
    assert [c["id"] for c in out.hits] == ["widgets/a", "widgets/b", "widgets/huge"]


def test_when_no_candidate_fits_the_budget_the_read_is_an_honest_fallback():
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    out = _layer(fake, batch_max_bytes=200).select_relevant("q", [_shared("a", "A", "x" * 500)])
    assert fake.calls == []
    assert out.ranking == RANKING_FALLBACK and "budget" in out.reason


def test_a_failed_later_batch_degrades_the_whole_read_and_sends_no_more():
    class FailSecond(FakeSystemOne):
        def ask(self, state, questions, *, model):
            if len(self.calls) == 1:
                self.calls.append({"state": state, "questions": questions, "model": model})
                raise SystemOneTransient("529")
            return super().ask(state, questions, model=model)
    fake = FailSecond(relevance(lambda card: 0.9))
    cands = _many(40)
    out = _layer(fake, batch_max_bytes=3000).select_relevant("q", cands)
    assert out.ranking == RANKING_FALLBACK
    assert [c["id"] for c in out.hits] == [c["id"] for c in cands]   # union order, all kept
    assert len(fake.calls) == 2                                       # stopped at the failure


@pytest.mark.parametrize("tamper", ["missing", "unasked", "nan", "out_of_range", "bool",
                                    "typed_as_choice"])
def test_a_response_that_does_not_answer_exactly_the_batch_degrades(tamper):
    def answers(state, questions):
        out = relevance(lambda card: 0.9)(state, questions)
        if tamper == "missing":
            out.pop("c1")
        elif tamper == "unasked":
            out["c999"] = {"type": "noul", "noul": 0.9}
        elif tamper == "nan":
            out["c1"] = {"type": "noul", "noul": math.nan}
        elif tamper == "out_of_range":
            out["c1"] = {"type": "noul", "noul": 1.5}
        elif tamper == "bool":
            out["c1"] = {"type": "noul", "noul": True}
        else:
            out["c1"] = {"type": "choice", "noul": 0.9}
        return out
    cands = _many(3)
    out = _layer(FakeSystemOne(answers)).select_relevant("q", cands)
    assert out.ranking == RANKING_FALLBACK
    assert [c["id"] for c in out.hits] == [c["id"] for c in cands]


def test_malformed_batches_count_toward_the_breaker():
    garbage = FakeSystemOne(lambda s, q: {})                         # answers nothing it was asked
    layer = _layer(garbage, breaker_threshold=2)
    layer.select_relevant("q1", _many(2))
    layer.select_relevant("q2", _many(2))
    calls_before = len(garbage.calls)
    layer.select_relevant("q3", _many(2))
    assert len(garbage.calls) == calls_before                        # the breaker opened


def test_cached_judgments_are_not_resent():
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    layer = _layer(fake)
    layer.select_relevant("q", _many(3))
    layer.select_relevant("q", _many(4))                             # 3 cached, 1 new
    assert len(fake.calls) == 2
    assert cards_sent(fake.calls[1]) == [project_card(_many(4)[3])]


def test_the_request_is_a_deterministic_function_of_query_and_union():
    runs = []
    for _ in range(2):
        fake = FakeSystemOne(relevance(lambda card: 0.9))
        _layer(fake).select_relevant("q", _many(10))
        runs.append(json.dumps(fake.calls))
    assert runs[0] == runs[1]


def test_judge_relevance_returns_raw_scores_without_applying_a_floor():
    fake = FakeSystemOne(relevance(lambda card: 0.2 if "Title 0" in card else 0.8))
    rel = _layer(fake).judge_relevance("q", _many(2))
    assert rel.ranking == RANKING_MODEL
    assert rel.scores == {"widgets/card-0": 0.2, "widgets/card-1": 0.8}


def test_reorder_promotes_only_candidates_at_or_above_the_floor():
    cands = [{"id": x} for x in "abcd"]
    scores = {"b": 0.1, "c": 0.6, "d": 0.9}                          # "a" was not judged
    assert [c["id"] for c in reorder(cands, scores, 0.5)] == ["d", "c", "a", "b"]
    assert [c["id"] for c in reorder(cands, scores, 0.0)] == ["d", "c", "b", "a"]
    assert [c["id"] for c in reorder(cands, scores, 0.95)] == ["a", "b", "c", "d"]
    assert [c["id"] for c in reorder(cands, {"c": 0.7, "d": 0.7}, 0.5)] == ["c", "d", "a", "b"]


def test_batch_budget_is_plumbed_from_settings():
    s = Settings(concepts_dir="x", ledger_dsn="x", typesafe_api_key="k",
                 systemone_batch_max_bytes=3000)
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    layer = SemanticLayer.from_settings(s, client=fake)
    assert layer is not None
    layer.select_relevant("q", _many(40))
    assert len(fake.calls) > 1
    assert all(fake.request_bytes(i) <= 3000 for i in range(len(fake.calls)))


# --- privacy, checked on every request of a whole read through the real door ---------------

def test_every_request_carries_no_client_identifier_body_id_path_or_unattested_text(tmp_path):
    """A union mixing attested shared cards, un-attested shared cards and the selected client's
    own memory, judged across several bounded requests. Every request may carry attested
    titles and descriptions and the query - nothing else: no body, no id path, no client
    identifier, and no un-attested or client-scoped text."""
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    for i in range(12):
        _write_card(concepts, f"widgets/shared-{i}", f"Allocation rule {i}",
                    f"public allocation wording {i}", body=f"BODY-SECRET-{i}",
                    product="widgets", shareable=True)
    for i in range(5):
        _write_card(concepts, f"widgets/private-{i}", f"Allocation private {i}",
                    f"UNATTESTED-TEXT-{i} allocation", product="widgets")
    _write_card(clients, "acme/memory/note", "Acme allocation note",
                "allocation CLIENT-SECRET-XYZ", shareable=True, status="approved")
    fake = FakeSystemOne(relevance(lambda card: 0.5))
    layer = _layer(fake, batch_max_bytes=1500)
    out = tools.find_concepts(concepts, "allocation", clients_dir=clients, client="acme",
                              semantic=layer)
    assert out["ranking"] == RANKING_MODEL and "ranked 12 of 18" in out["reason"]
    assert len(fake.calls) > 1
    for call in fake.calls:
        blob = json.dumps(call, ensure_ascii=False)
        assert "acme" not in blob.lower()                             # no client identifier
        assert "BODY-SECRET" not in blob                               # no body
        assert "UNATTESTED-TEXT" not in blob                           # no un-attested text
        assert "CLIENT-SECRET" not in blob                             # no client-scoped text
        assert "widgets/" not in blob and "clients/" not in blob      # no id path


def test_even_an_attest_everything_policy_never_sends_the_selected_clients_memory(tmp_path):
    """The client tier is refused structurally, not by attestation: a policy that attests
    every card (the counterfactual an operator might run to size the layer) still never
    sends the selected client's memory, its id, or the client's name."""
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    _write_card(concepts, "widgets/shared", "Allocation rule", "public allocation wording",
                product="widgets")
    _write_card(clients, "acme/memory/note", "Acme allocation note",
                "allocation CLIENT-SECRET-XYZ", status="approved")
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    layer = _layer(fake, shareable=lambda card: True)
    out = tools.find_concepts(concepts, "allocation", clients_dir=clients, client="acme",
                              semantic=layer)
    assert {h["id"] for h in out["hits"]} == {"widgets/shared", "clients/acme/memory/note"}
    assert len(fake.calls) == 1 and len(fake.calls[0]["questions"]) == 1
    blob = fake.seen_text()
    assert "CLIENT-SECRET" not in blob and "acme" not in blob.lower() and "clients/" not in blob


def test_zero_egress_when_nothing_in_the_union_is_attested(tmp_path):
    concepts = tmp_path / "concepts"
    clients = tmp_path / "clients"
    for i in range(5):
        _write_card(concepts, f"widgets/private-{i}", f"Allocation {i}", "allocation wording",
                    product="widgets")
    _write_card(clients, "acme/memory/note", "Note", "allocation", shareable=True, status="approved")
    fake = FakeSystemOne(relevance(lambda card: 0.9))
    out = tools.find_concepts(concepts, "allocation", clients_dir=clients, client="acme",
                              semantic=_layer(fake))
    assert fake.calls == []                                           # nothing left the process
    assert out["ranking"] == RANKING_FALLBACK
    assert out["reason"] == "no egress-eligible candidates"
    assert len(out["hits"]) == 6                                      # recall untouched


# --- consequential ambiguity: abstain ----------------------------------------------------

def _choice_client(choice, probabilities, confidence):
    def answers(state, questions):
        return {"verdict": {"type": "choice", "choice": choice, "probabilities": probabilities,
                            "confidence": confidence}}
    return FakeSystemOne(answers)


def test_judge_abstains_when_the_positive_option_ties_another():
    """A tie for the top probability is not a decision, whatever confidence is reported:
    a write is never proposed on a coin flip."""
    client = _choice_client("yes", {"yes": 0.5, "no": 0.5}, 0.9)
    assert _judge(_layer(client)) is Verdict.ABSTAIN


def test_judge_abstains_on_an_option_that_was_not_offered():
    """A Choice is a pick from a closed set: an answer naming an option the caller did not
    offer is not a judgment on it, so the consequential path abstains."""
    client = _choice_client("maybe", {"maybe": 0.95, "yes": 0.05}, 0.95)
    assert _judge(_layer(client)) is Verdict.ABSTAIN


def test_judge_abstains_when_the_choice_is_not_the_most_probable_option():
    """The answer's distribution states what the model actually favours: a choice that is
    not its most probable option is no choice at all, so the consequential path abstains."""
    client = _choice_client("yes", {"yes": 0.2, "no": 0.8}, 0.9)
    assert _judge(_layer(client)) is Verdict.ABSTAIN
