"""The relevance-floor calibration harness: it records ONE judgment per labelled query through
the same batched, privacy-projected path serving uses, then chooses a floor on a calibration
split and reports it on a held-out split, offline. It never prints a query, a card id, a case
id or a client, and it abstains from a verdict the evidence does not support."""
from __future__ import annotations

import json
import os
import subprocess

import pytest
import yaml

from hive.gen.facet_taxonomy import FacetDimension
from hive.gen.systemone import SystemOneTransient, encode_request
from hive.serve import calibrate
from hive.serve.calibrate import (
    FLOORS,
    Case,
    CountingClient,
    assign_split,
    bootstrap_delta_ci,
    choose_floor,
    evaluate,
    first_gold_rank,
    read_records,
    record_cases,
    summarize,
    write_records,
)
from hive.serve.config import Settings, get_settings
from hive.serve.resolver import load_index
from hive.serve.semantic import RANKING_FALLBACK, RANKING_MODEL, SemanticLayer, relevance_question


def _relevance_client(score):
    """A SystemOne stand-in answering every relevance question by `score(card_text)`."""
    class Fake:
        def __init__(self):
            self.calls: list[dict] = []

        def ask(self, state, questions, *, model):
            self.calls.append({"state": state, "questions": questions, "model": model})
            return {"model": model, "usage": {"input_tokens": 1},
                    "answers": {qid: {"type": "noul", "noul": score(q["instructions"]["card"])}
                                for qid, q in questions.items()}}
    return Fake()


def _write(root, path, title, desc, **fm):
    p = root / f"{path}.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("---\n" + yaml.safe_dump({"title": title, "description": desc, **fm},
                                          sort_keys=False) + "---\n\nBODY-TEXT\n")


def _case(case, split, union, scores, gold, ranking=RANKING_MODEL, reason="r"):
    return Case(case=case, split=split, gold=tuple(gold), union=tuple(union),
                scores=dict(scores), ranking=ranking, reason=reason, calls=1,
                request_bytes=10, wall_ms=None)


# --- the offline arithmetic ------------------------------------------------------------

def test_first_gold_rank_is_one_based_and_none_when_absent():
    assert first_gold_rank(["a", "b", "c"], {"b"}) == 2
    assert first_gold_rank(["a", "b", "c"], {"z"}) is None


def test_evaluate_scores_the_deterministic_order_and_a_floor():
    """Gold sits third in the union; the model scores it highest. At floor 0.5 only the
    gold card clears the floor and moves first; with no floor the union order stands."""
    c = _case("x", "heldout", ["a", "b", "g"], {"a": 0.2, "b": 0.4, "g": 0.9}, ["g"])
    assert evaluate([c], None) == {"mrr": pytest.approx(1 / 3), "hit@1": 0.0, "hit@5": 1.0,
                                   "hit@10": 1.0}
    assert evaluate([c], 0.5)["mrr"] == 1.0
    assert evaluate([c], 0.95)["mrr"] == pytest.approx(1 / 3)     # nothing clears the floor


def test_a_degraded_case_is_evaluated_in_union_order_at_every_floor():
    """A degraded read serves the deterministic order, so that is what it is scored on -
    even when a records file carries scores for it."""
    c = _case("x", "heldout", ["a", "g"], {"g": 0.9}, ["g"], ranking=RANKING_FALLBACK)
    assert evaluate([c], 0.0)["mrr"] == 0.5 == evaluate([c], None)["mrr"]


def test_a_gold_card_outside_the_union_scores_zero():
    c = _case("x", "heldout", ["a", "b"], {"a": 0.9}, ["g"])
    assert evaluate([c], 0.0)["mrr"] == 0.0


def test_choose_floor_maximises_calibration_mrr():
    # Gold is first in the union but judged below a distractor (0.3 against 0.6): any floor
    # that promotes the distractor demotes gold, and a floor above both only ties the
    # deterministic order. A tie goes to the deterministic order, so no floor is chosen.
    cases = [_case("x", "calibration", ["g", "d"], {"g": 0.3, "d": 0.6}, ["g"])]
    assert choose_floor(cases) is None
    # Here judging helps: gold is last in the union and judged highest.
    cases = [_case("y", "calibration", ["d", "e", "g"], {"d": 0.4, "e": 0.1, "g": 0.8}, ["g"])]
    chosen = choose_floor(cases)
    assert chosen is not None and evaluate(cases, chosen)["mrr"] == 1.0


def test_choose_floor_breaks_ties_toward_the_most_conservative_floor():
    """Every floor up to 0.8 puts gold first and scores the same, so the highest of them is
    chosen: it promotes the fewest candidates, changing the deterministic order the least."""
    cases = [_case("y", "calibration", ["d", "g"], {"d": 0.4, "g": 0.8}, ["g"])]
    assert choose_floor(cases) == max(f for f in FLOORS if f <= 0.8)


def test_bootstrap_ci_is_seeded_and_brackets_the_point_estimate():
    # Unions of varied length with gold last, judged relevant in most cases: the per-query
    # differences take many values, so an unseeded resample would move the interval.
    cases = [_case(f"h{i}", "heldout", [f"d{j}" for j in range(1 + i % 9)] + ["g"],
                   {"g": 0.9 if i % 4 else 0.05}, ["g"]) for i in range(120)]
    lo, hi = bootstrap_delta_ci(cases, 0.5, seed=7)
    assert (lo, hi) == bootstrap_delta_ci(cases, 0.5, seed=7)        # reproducible
    assert (lo, hi) != bootstrap_delta_ci(cases, 0.5, seed=8)        # and genuinely resampled
    point = evaluate(cases, 0.5)["mrr"] - evaluate(cases, None)["mrr"]
    assert lo <= point <= hi
    assert bootstrap_delta_ci(cases, None, seed=7) == (0.0, 0.0)      # nothing changes


# --- splits ---------------------------------------------------------------------------

def test_an_explicit_split_is_honoured_and_an_unknown_one_refused():
    assert assign_split({"id": "a", "split": "heldout"}, 0.5) == "heldout"
    assert assign_split({"id": "a", "split": "calibration"}, 0.5) == "calibration"
    with pytest.raises(SystemExit):
        assign_split({"id": "a", "split": "train"}, 0.5)


def test_the_hash_split_is_deterministic_and_close_to_the_fraction():
    rows = [{"id": f"q{i}"} for i in range(400)]
    first = [assign_split(r, 0.5) for r in rows]
    assert first == [assign_split(r, 0.5) for r in rows]
    assert 150 < first.count("heldout") < 250


# --- verdicts: abstain unless the evidence is unambiguous -------------------------------

def _population(n_cal, n_held, *, gold_score):
    """Gold last in a two-card union; the model scores it `gold_score` over a 0.1 distractor."""
    out = []
    for split, n in (("calibration", n_cal), ("heldout", n_held)):
        out += [_case(f"{split}{i}", split, ["d", "g"], {"d": 0.1, "g": gold_score}, ["g"])
                for i in range(n)]
    return out


def _summary(cases):
    return summarize({"model": "jev-1.13.0", "configured_floor": 0.5}, cases, seed=1)


def test_verdict_is_a_calibrated_gain_only_when_the_held_out_interval_clears_zero():
    s = _summary(_population(40, 40, gold_score=0.9))
    assert s["verdict"] == "calibrated_gain"
    assert s["heldout"]["delta_mrr_ci95"][0] > 0


def test_verdict_is_no_calibrated_gain_when_the_model_does_not_help():
    s = _summary(_population(40, 40, gold_score=0.05))
    assert s["verdict"] == "no_calibrated_gain"


def test_a_floor_that_only_helped_the_calibration_split_is_not_a_gain():
    """The floor is chosen on calibration queries and judged on held-out ones, so a floor
    that fits the first set and does nothing on the second is reported as no gain."""
    cases = [c for c in _population(40, 0, gold_score=0.9)]
    cases += [c for c in _population(0, 40, gold_score=0.05)]
    s = _summary(cases)
    assert s["chosen_floor"] is not None
    assert s["verdict"] == "no_calibrated_gain"


def test_a_positive_held_out_mean_is_not_a_gain_until_its_interval_clears_zero():
    """Three held-out questions helped and two hurt: the mean moves up, but a resample can
    as easily move it down, so the evidence does not support a gain."""
    cases = _population(40, 0, gold_score=0.9)                       # the floor is chosen here
    gains = [_case(f"g{i}", "heldout", ["d", "g"], {"d": 0.1, "g": 0.9}, ["g"]) for i in range(3)]
    losses = [_case(f"l{i}", "heldout", ["g", "d"], {"g": 0.1, "d": 0.95}, ["g"])
              for i in range(2)]
    flat = [_case(f"f{i}", "heldout", ["d", "g"], {"d": 0.1, "g": 0.1}, ["g"]) for i in range(35)]
    s = _summary(cases + gains + losses + flat)
    assert s["chosen_floor"] is not None and s["heldout"]["delta_mrr"] > 0
    assert s["heldout"]["delta_mrr_ci95"][0] <= 0
    assert s["verdict"] == "no_calibrated_gain"


def test_verdict_refuses_to_judge_on_too_few_queries():
    s = _summary(_population(10, 40, gold_score=0.9))
    assert s["verdict"] == "insufficient_data"


def test_verdict_is_no_judgments_when_every_read_degraded():
    cases = [_case(f"c{i}", split, ["d", "g"], {}, ["g"], ranking=RANKING_FALLBACK)
             for i, split in enumerate(["calibration", "heldout"] * 40)]
    assert _summary(cases)["verdict"] == "no_judgments"


def test_min_split_counts_only_judged_reads():
    """A read that judged nothing counts nothing toward MIN_SPLIT: 40 rows per split with
    35 of each answered by no one (structural no-egress fallback) is a handful of judged
    questions, not the 30+30 the verdict table promises, so the verdict is withheld."""
    cases = []
    for split in ("calibration", "heldout"):
        for i in range(40):
            skipped = i >= 5
            cases.append(_case(
                f"{split}{i}", split, ["d", "g"],
                {} if skipped else {"d": 0.1, "g": 0.9}, ["g"],
                ranking=RANKING_FALLBACK if skipped else RANKING_MODEL,
                reason="no egress-eligible candidates" if skipped else "r"))
    s = _summary(cases)
    assert s["judged_queries"] == 10
    assert s["queries"] == {"calibration": 40, "heldout": 40}
    assert s["verdict"] == "insufficient_data"


def test_a_single_degraded_read_withholds_a_quality_verdict():
    """One open-breaker or failed call anywhere in the trial means the run was interrupted:
    neither `calibrated_gain` nor `no_calibrated_gain` is trustworthy, even with 40 judged
    questions in each split."""
    cases = _population(40, 40, gold_score=0.9)
    cases[17] = _case("x", "calibration", ["d", "g"], {}, ["g"],
                      ranking=RANKING_FALLBACK, reason="system one call failed")
    s = _summary(cases)
    assert s["degraded_queries"] == 1
    assert s["verdict"] == "degraded_trial"


def test_structural_no_egress_fallbacks_do_not_withhold_a_verdict():
    """A read that judged nothing because nothing was egress-eligible is a property of the
    corpus, not a degraded measurement: it is counted separately and does not disqualify
    the verdict the judged reads support."""
    cases = _population(40, 40, gold_score=0.9)
    cases += [Case(case="s", split="heldout", gold=("g",), union=("d",), scores={},
                   ranking=RANKING_FALLBACK, reason="no egress-eligible candidates",
                   calls=0, request_bytes=0, wall_ms=None)]
    s = _summary(cases)
    assert s["verdict"] == "calibrated_gain"
    assert s["degraded_queries"] == 0
    assert s["fallback_reasons"] == {"no egress-eligible candidates": 1}


# --- recording: one request per query, through the real door's union --------------------

def _corpus(tmp_path):
    concepts = tmp_path / "concepts"
    for i in range(6):
        _write(concepts, f"widgets/filler-{i}", f"Allocation note {i}", "allocation wording",
               product="widgets", shareable=True)
    _write(concepts, "widgets/gold", "Allocation gold", "the allocation answer",
           product="widgets", shareable=True)
    return concepts


def _layer(client, **over):
    kw = {"model": "jev-1.13.0", "taxonomy": [], "relevance_floor": 0.5,
          "sufficiency_floor": 0.5, "confidence_floor": 0.6, "keyword_limit": 40,
          "max_candidates": 60, "cache_ttl_s": 0.0, "breaker_threshold": 5,
          "breaker_cooldown_s": 30.0, "batch_max_bytes": 64_000}
    kw.update(over)
    return SemanticLayer(client, **kw)


def test_record_cases_makes_one_request_per_query_and_keeps_no_query_text(tmp_path):
    concepts = _corpus(tmp_path)
    inner = _relevance_client(lambda card: 0.9 if "answer" in card else 0.1)
    client = CountingClient(inner)
    rows = [{"id": f"q{i}", "question": f"allocation question {i}",
             "expected_card_ids": ["widgets/gold"], "split": "heldout"} for i in range(3)]
    cases = record_cases(rows, load_index(concepts), _layer(client), client, heldout_fraction=0.5)
    assert [c.calls for c in cases] == [1, 1, 1]                   # measured at the boundary
    assert client.requests == 3 == len(inner.calls)
    assert all(c.request_bytes > 0 for c in cases)
    assert cases[0].scores["widgets/gold"] == 0.9
    assert set(cases[0].union) == {f"widgets/filler-{i}" for i in range(6)} | {"widgets/gold"}
    assert "allocation question" not in json.dumps([c._asdict() for c in cases])


def test_record_cases_union_includes_cards_reached_through_cited_record_identifiers(tmp_path):
    from tests.serve.test_exact_id_and_scoped_records import _write_card, _write_doc_record

    concepts = _corpus(tmp_path)
    shared_records = tmp_path / "records"
    cite = _write_doc_record(
        shared_records / "core", "core", "error-catalog", "v1",
        sections=[("codes", "Codes", "Error ERR::1010 indicates a buffer overflow.")],
    )
    _write_card(concepts, "core/errors", title="Buffer Handling",
                description="Overview of buffer handling.", shareable=True, sources=[cite])
    rows = [{"id": "q0", "question": "ERR::1010", "expected_card_ids": ["core/errors"],
             "split": "heldout"}]

    def union(**kw):
        client = CountingClient(_relevance_client(lambda card: 0.9))
        cases = record_cases(rows, load_index(concepts), _layer(client), client,
                             heldout_fraction=0.5, **kw)
        return cases[0].union

    assert "core/errors" not in union()
    assert union(records_dir=shared_records)[0] == "core/errors"


def test_a_failed_facet_routing_request_is_a_degraded_read(tmp_path):
    """A routing request that fails leaves the union without the facet arm and would look
    exactly like 'no confident facet': the case must be recorded degraded or the floor and
    verdict would rest on a union serving would not have built."""
    class RoutingFailsOnce:
        def __init__(self):
            self.calls = 0

        def ask(self, state, questions, *, model):
            self.calls += 1
            if self.calls == 1:
                raise SystemOneTransient("529")
            return {"model": model,
                    "answers": {qid: {"type": "noul", "noul": 0.9}
                                for qid, q in questions.items()}}

    concepts = _corpus(tmp_path)
    inner = RoutingFailsOnce()
    client = CountingClient(inner)
    taxonomy = [FacetDimension("topic", {"allocation": "allocating"})]
    layer = _layer(client, taxonomy=taxonomy)
    rows = [{"id": "q0", "question": "allocation question one",
             "expected_card_ids": ["widgets/gold"]},
            {"id": "q1", "question": "allocation question two",
             "expected_card_ids": ["widgets/gold"]}]
    cases = record_cases(rows, load_index(concepts), layer, client, heldout_fraction=0.5)
    assert cases[0].ranking == RANKING_FALLBACK
    assert cases[0].reason == "facet routing failed"
    assert cases[0].scores == {}
    assert cases[1].ranking == RANKING_MODEL
    s = summarize({"model": "jev-1.13.0", "configured_floor": 0.5}, cases, seed=1)
    assert s["degraded_queries"] == 1
    assert s["verdict"] == "degraded_trial"


def test_a_failed_routing_request_degrades_a_read_that_then_fell_back_structurally(tmp_path):
    """A routing failure on a query whose only reachable card is the facet bucket leaves an
    empty union, which the judge reports as a structural 'no egress-eligible candidates':
    the case must still be recorded degraded, or a run of such rows would issue a verdict
    over unions serving would not have built."""
    class RoutingFailsOnce:
        def __init__(self):
            self.calls = 0

        def ask(self, state, questions, *, model):
            self.calls += 1
            if self.calls == 1:
                raise SystemOneTransient("529")
            out = {}
            for qid, q in questions.items():
                if q["type"] == "choice":
                    out[qid] = {"type": "choice", "choice": "allocation",
                                "probabilities": {"allocation": 0.9, "none": 0.1}, "confidence": 0.9}
                else:
                    out[qid] = {"type": "noul", "noul": 0.9}
            return {"model": model, "answers": out}

    concepts = _corpus(tmp_path)
    _write(concepts, "widgets/gold", "Allocation gold", "the allocation answer",
           product="widgets", shareable=True, facets={"topic": "allocation"})
    inner = RoutingFailsOnce()
    client = CountingClient(inner)
    taxonomy = [FacetDimension("topic", {"allocation": "allocating"})]
    rows = [{"id": "q0", "question": "zzzz question",
             "expected_card_ids": ["widgets/gold"]},
            {"id": "q1", "question": "zzzz question",
             "expected_card_ids": ["widgets/gold"]}]
    cases = record_cases(rows, load_index(concepts), _layer(client, taxonomy=taxonomy),
                         client, heldout_fraction=0.5)
    assert cases[0].ranking == RANKING_FALLBACK
    assert cases[0].reason == "facet routing failed"
    assert cases[0].union == ()                       # nothing left without the facet arm
    assert cases[1].ranking == RANKING_MODEL
    assert cases[1].union == ("widgets/gold",)        # reachable once routing works
    s = summarize({"model": "jev-1.13.0", "configured_floor": 0.5}, cases, seed=1)
    assert s["degraded_queries"] == 1
    assert s["verdict"] == "degraded_trial"


def _routed_client(choice_answer, score):
    """A SystemOne stand-in answering both routing Choices (string instructions) and
    relevance Nouls (structured instructions carrying the card)."""
    class Fake:
        def __init__(self):
            self.calls = 0

        def ask(self, state, questions, *, model):
            self.calls += 1
            out = {}
            for qid, q in questions.items():
                if q["type"] == "choice":
                    out[qid] = choice_answer()
                else:
                    out[qid] = {"type": "noul", "noul": score(q["instructions"]["card"])}
            return {"model": model, "answers": out}
    return Fake()


def test_a_successful_routing_request_is_not_degraded(tmp_path):
    """A routing request that works keeps its case a normal judged one: the failure signal
    is per request, so success anywhere in the read is not mislabelled."""
    concepts = _corpus(tmp_path)
    inner = _routed_client(
        lambda: {"type": "choice", "choice": "allocation",
                 "probabilities": {"allocation": 0.9, "none": 0.1}, "confidence": 0.9},
        lambda card: 0.9)
    client = CountingClient(inner)
    taxonomy = [FacetDimension("topic", {"allocation": "allocating"})]
    rows = [{"id": "q0", "question": "allocation question",
             "expected_card_ids": ["widgets/gold"]}]
    cases = record_cases(rows, load_index(concepts), _layer(client, taxonomy=taxonomy),
                         client, heldout_fraction=0.5)
    assert cases[0].ranking == RANKING_MODEL
    assert cases[0].reason.startswith("model jev-1.13.0 ranked")
    s = summarize({"model": "jev-1.13.0", "configured_floor": 0.5}, cases, seed=1)
    assert s["degraded_queries"] == 0


def test_the_bytes_counted_are_the_bytes_sent():
    client = CountingClient(_relevance_client(lambda card: 0.5))
    questions = {"c0": relevance_question("Café\nnaïve")}
    client.ask({"query": "déjà vu"}, questions, model="jev-1.13.0")
    assert client.bytes == len(encode_request({"query": "déjà vu"}, questions, "jev-1.13.0"))


@pytest.mark.parametrize("bad", [
    {"id": "b", "expected_card_ids": ["widgets/gold"]},
    {"id": "b", "question": "  ", "expected_card_ids": ["widgets/gold"]},
    {"id": "b", "question": 7, "expected_card_ids": ["widgets/gold"]},
    {"id": "b", "question": "allocation", "expected_card_ids": "widgets/gold"},
    {"id": "b", "question": "allocation", "expected_card_ids": [7]},
    {"id": "b", "question": "allocation", "expected_card_ids": ["widgets/gold"],
     "client": ["acme"]},
    {"id": "b", "question": "allocation", "expected_card_ids": ["widgets/gold"], "product": 3},
    "not an object",
])
def test_a_malformed_row_is_refused_before_any_request_is_sent(tmp_path, bad):
    """Found halfway through, a bad row would end a run whose earlier judgments were already
    paid for - and a string of gold ids would be scored one character at a time, as misses."""
    concepts = _corpus(tmp_path)
    inner = _relevance_client(lambda card: 0.5)
    client = CountingClient(inner)
    rows = [{"id": "ok", "question": "allocation", "expected_card_ids": ["widgets/gold"]}, bad]
    with pytest.raises(SystemExit, match="row 2"):
        record_cases(rows, load_index(concepts), _layer(client), client, heldout_fraction=0.5)
    assert client.requests == 0 and inner.calls == []


def test_a_bad_split_is_refused_before_any_request_is_sent(tmp_path):
    concepts = _corpus(tmp_path)
    inner = _relevance_client(lambda card: 0.5)
    client = CountingClient(inner)
    rows = [{"id": "ok", "question": "allocation", "expected_card_ids": ["widgets/gold"]},
            {"id": "bad", "question": "allocation", "expected_card_ids": ["widgets/gold"],
             "split": "train"}]
    with pytest.raises(SystemExit):
        record_cases(rows, load_index(concepts), _layer(client), client, heldout_fraction=0.5)
    assert client.requests == 0 and inner.calls == []


def test_rows_without_gold_are_counted_not_silently_dropped(
        tmp_path, monkeypatch, capsys, isolated_env):
    concepts = _corpus(tmp_path)
    monkeypatch.setattr(calibrate, "HttpSystemOne",
                        lambda key, timeout_s: _relevance_client(lambda card: 0.5))
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(concepts))
    path = tmp_path / "labelled.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in (
        {"id": "a", "question": "allocation", "expected_card_ids": ["widgets/gold"]},
        {"id": "b", "question": "allocation", "expected_card_ids": []},
        {"id": "c", "question": "allocation"})) + "\n")
    assert calibrate.main([str(path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["rows_without_gold_skipped"] == 2
    assert sum(summary["queries"].values()) == 1


def test_records_round_trip_to_the_same_summary(tmp_path):
    cases = _population(40, 40, gold_score=0.9)
    header = {"model": "jev-1.13.0", "configured_floor": 0.5}
    path = tmp_path / "records.jsonl"
    write_records(path, header, cases)
    header2, cases2 = read_records(path)
    assert summarize(header2, cases2, seed=3) == summarize(header, cases, seed=3)


# --- the command: aggregate-only output, and refusals ------------------------------------

@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for key in list(os.environ):
        if key.lower() in Settings.model_fields or key.lower().startswith("jev_"):
            monkeypatch.delenv(key, raising=False)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _labelled(tmp_path, n=4, client=None):
    path = tmp_path / "labelled.jsonl"
    rows = [{"id": f"case-secret-{i}", "question": f"QUERY-SECRET allocation {i}",
             "expected_card_ids": ["widgets/gold"], "client": client,
             "split": "calibration" if i % 2 else "heldout"} for i in range(n)]
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    return path


def test_main_prints_aggregates_only_and_writes_records_without_query_text(
        tmp_path, monkeypatch, capsys, isolated_env):
    concepts = _corpus(tmp_path)
    clients = tmp_path / "clients"
    _write(clients, "acme/memory/note", "Acme allocation note", "allocation", status="approved")
    fake = _relevance_client(lambda card: 0.9 if "answer" in card else 0.1)
    subprocess.run(["git", "init", "-q"], check=True)
    (tmp_path / ".gitignore").write_text("private/\n")
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(concepts))
    monkeypatch.setenv("CLIENTS_DIR", str(clients))
    records = tmp_path / "private" / "records.jsonl"
    assert calibrate.main([str(_labelled(tmp_path, client="acme")),
                           "--records", str(records)]) == 0
    out = capsys.readouterr().out
    summary = json.loads(out)
    assert summary["queries"] == {"calibration": 2, "heldout": 2}
    assert summary["remote_calls_per_query"]["max"] == 1
    for secret in ("QUERY-SECRET", "case-secret", "widgets/", "acme", "clients/"):
        assert secret not in out                                    # aggregates only
    assert "QUERY-SECRET" not in records.read_text()                 # records keep no query
    assert all("acme" not in json.dumps(c).lower() for c in fake.calls)   # nor egressed


def test_main_refuses_a_trackable_records_path_before_any_paid_call(
        tmp_path, monkeypatch, isolated_env):
    """A records file inside a git work tree and not ignored by it could be committed, and
    it holds gold and union card ids: refused before any request is sent."""
    subprocess.run(["git", "init", "-q"], check=True)
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    path = _labelled(tmp_path)
    with pytest.raises(SystemExit, match="--records") as refused:
        calibrate.main([str(path), "--records", "records.jsonl"])
    assert "records.jsonl" in str(refused.value)
    assert fake.calls == []                                    # nothing was paid for


def test_main_refuses_a_records_path_under_a_regular_file_before_any_paid_call(
        tmp_path, monkeypatch, isolated_env):
    """A destination that would have to be written through a path component that exists as
    a regular file can never be created: the guard refuses it before any row is paid for,
    instead of failing at write time after the archive was already paid for."""
    (tmp_path / "blocker").write_text("a file, not a directory")
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    with pytest.raises(SystemExit, match="--records") as refused:
        calibrate.main([str(_labelled(tmp_path)), "--records",
                        str(tmp_path / "blocker" / "nested" / "records.jsonl")])
    assert "records.jsonl" in str(refused.value)
    assert fake.calls == []                                    # nothing was paid for


def test_main_refuses_a_records_path_under_a_dangling_symlink_before_any_paid_call(
        tmp_path, monkeypatch, isolated_env):
    """A dangling symlink ancestor occupies its name but is not a directory, so `mkdir`
    could never build the destination under it either: refused before any paid call."""
    (tmp_path / "blocker").symlink_to(tmp_path / "nowhere")
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    with pytest.raises(SystemExit, match="--records") as refused:
        calibrate.main([str(_labelled(tmp_path)), "--records",
                        str(tmp_path / "blocker" / "records.jsonl")])
    assert "records.jsonl" in str(refused.value)
    assert fake.calls == []                                    # nothing was paid for


def test_main_refuses_a_records_path_with_dotdot_through_a_regular_file(
        tmp_path, monkeypatch, isolated_env):
    """Resolution collapses `afile/..` away, so a guard that only checked the resolved
    path missed that the write would have to traverse a regular file: the as-given path
    is walked, and such a destination is refused before any paid call."""
    (tmp_path / "blocker").write_text("a file, not a directory")
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    records = tmp_path / "blocker" / ".." / "nested" / "records.jsonl"
    assert ".." in str(records)
    with pytest.raises(SystemExit, match="--records") as refused:
        calibrate.main([str(_labelled(tmp_path)), "--records", str(records)])
    assert "records.jsonl" in str(refused.value)
    assert fake.calls == []                                    # nothing was paid for


def test_main_writes_records_to_a_git_ignored_path(tmp_path, monkeypatch, capsys, isolated_env):
    """The documented canonical target, `.data/calibration/records.jsonl` under a `.data/`
    ignore rule, passes the guard and is written."""
    subprocess.run(["git", "init", "-q"], check=True)
    (tmp_path / ".gitignore").write_text(".data/\n")
    fake = _relevance_client(lambda card: 0.9 if "answer" in card else 0.1)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    records = tmp_path / ".data" / "calibration" / "records.jsonl"
    assert calibrate.main([str(_labelled(tmp_path)), "--records", str(records)]) == 0
    assert records.exists()


def test_main_writes_records_outside_the_git_work_tree(tmp_path, monkeypatch, capsys,
                                                       isolated_env):
    """A path outside the repository cannot be committed from it, so the guard lets it
    through - the safe branch of the refuse-or-prove contract."""
    subprocess.run(["git", "init", "-q"], check=True)
    outside = tmp_path.parent / f"{tmp_path.name}-out" / "records.jsonl"
    outside.parent.mkdir()
    fake = _relevance_client(lambda card: 0.9 if "answer" in card else 0.1)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    assert calibrate.main([str(_labelled(tmp_path)), "--records", str(outside)]) == 0
    assert outside.exists()


def test_records_path_resolves_symlinks_before_the_guard(
        tmp_path, monkeypatch, capsys, isolated_env):
    """A symlink inside the work tree pointing outside it resolves outside, so the file it
    names cannot be committed: allowed, exactly as the real path would be."""
    subprocess.run(["git", "init", "-q"], check=True)
    outside = tmp_path.parent / f"{tmp_path.name}-link" / "records.jsonl"
    outside.parent.mkdir()
    link = tmp_path / "records-link.jsonl"
    link.symlink_to(outside)
    fake = _relevance_client(lambda card: 0.9 if "answer" in card else 0.1)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    assert calibrate.main([str(_labelled(tmp_path)), "--records", str(link)]) == 0
    assert outside.exists()


def test_main_refuses_a_trackable_records_path_in_another_repository(
        tmp_path, monkeypatch, isolated_env):
    """The guard keys on the destination, not on the process working directory: a records
    file inside ANY git work tree that does not ignore it could be committed there, even
    when the run's own repository would never see it."""
    subprocess.run(["git", "init", "-q"], check=True)                 # this run's repo
    other = tmp_path.parent / f"{tmp_path.name}-other-repo"
    other.mkdir()
    subprocess.run(["git", "init", "-q"], check=True, cwd=other)      # a second repo
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    with pytest.raises(SystemExit, match="--records") as refused:
        calibrate.main([str(_labelled(tmp_path)),
                        "--records", str(other / "records.jsonl")])
    assert "records.jsonl" in str(refused.value)
    assert fake.calls == []                                    # nothing was paid for


def test_main_allows_an_out_of_repo_records_path_from_outside_any_repository(
        tmp_path, monkeypatch, capsys, isolated_env):
    """Nothing git could track is anywhere near this run: the working directory is not in a
    repository and neither is the destination, so the previous false refusal - which keyed
    on the working directory and only let an out-of-repo run through once it was in one -
    must not stand in the way of a genuinely untrackable destination."""
    records = tmp_path / "out" / "records.jsonl"
    records.parent.mkdir()
    fake = _relevance_client(lambda card: 0.9 if "answer" in card else 0.1)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    assert calibrate.main([str(_labelled(tmp_path)), "--records", str(records)]) == 0
    assert records.exists()


def test_main_refuses_when_git_is_missing(tmp_path, monkeypatch, isolated_env):
    """No git binary means nothing can be proven about the destination: the guard refuses
    cleanly and before any paid call, instead of crashing with a traceback."""
    def no_git(argv, **kw):
        raise FileNotFoundError("git")
    monkeypatch.setattr(calibrate.subprocess, "run", no_git)
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    with pytest.raises(SystemExit, match="git is not available"):
        calibrate.main([str(_labelled(tmp_path)), "--records", "records.jsonl"])
    assert fake.calls == []


def test_main_refuses_an_outside_looking_path_that_resolves_into_the_work_tree(
        tmp_path, monkeypatch, isolated_env):
    """A symlink can point a path that looks outside the repository back into it: the guard
    checks the resolved destination, so the file cannot be written where `git add -A` would
    commit it through a disguise."""
    subprocess.run(["git", "init", "-q"], check=True)
    alias = tmp_path.parent / f"{tmp_path.name}-alias"
    alias.mkdir()
    link = alias / "records.jsonl"
    link.symlink_to(tmp_path / "records.jsonl")          # resolves INSIDE the repo
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    with pytest.raises(SystemExit, match="--records"):
        calibrate.main([str(_labelled(tmp_path)), "--records", str(link)])
    assert fake.calls == []


def test_main_refuses_a_dangling_gitfile_destination(
        tmp_path, monkeypatch, isolated_env):
    """A `.git` file pointing at a missing gitdir (a pruned worktree, a moved repository)
    makes git answer 'not a git repository: <path>' - a different, non-proof message. The
    directory then sits inside the enclosing repository, which would stage anything written
    under it, so the guard must refuse the destination instead of treating git's answer as
    proof of 'outside'."""
    subprocess.run(["git", "init", "-q"], check=True)
    stale = tmp_path / "stale"
    stale.mkdir()
    (stale / ".git").write_text("gitdir: /nonexistent/.git/worktrees/x\n")
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    with pytest.raises(SystemExit, match="--records") as refused:
        calibrate.main([str(_labelled(tmp_path)),
                        "--records", str(stale / "records.jsonl")])
    message = str(refused.value)
    assert "records.jsonl" in message
    assert "not a git repository" not in message            # git's stderr is not echoed
    assert "/nonexistent" not in message                    # nor the pointer's target
    assert "git-ignored" not in message                     # ignoring cannot help here
    assert fake.calls == []                                 # nothing was paid for


def test_main_refuses_a_records_path_hidden_from_git_by_a_discovery_ceiling(
        tmp_path, monkeypatch, isolated_env):
    """GIT_CEILING_DIRECTORIES can stop git from discovering the work tree a destination
    actually lives in, which would make a trackable path look unprovable and write private
    card ids where `git add -A` from the repository root stages them: the guard must not
    inherit the caller's git steering."""
    subprocess.run(["git", "init", "-q"], check=True)
    (tmp_path / "scratch").mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    with pytest.raises(SystemExit, match="--records"):
        calibrate.main([str(_labelled(tmp_path)),
                        "--records", str(tmp_path / "scratch" / "records.jsonl")])
    assert fake.calls == []                                    # nothing was paid for


def test_main_allows_an_out_of_repo_records_path_under_a_foreign_locale(
        tmp_path, monkeypatch, capsys, isolated_env):
    """Git's 'not a git repository' answer is the guard's proof of 'outside', but that
    message is localized: under a German locale git says something else, and a guard
    matching the English phrase would falsely refuse every out-of-repo destination. Git is
    pinned to C output, so the proof still works wherever the command runs."""
    monkeypatch.setenv("LANGUAGE", "de")
    monkeypatch.setenv("LANG", "de_DE.UTF-8")
    records = tmp_path / "out" / "records.jsonl"
    records.parent.mkdir()
    fake = _relevance_client(lambda card: 0.9 if "answer" in card else 0.1)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    assert calibrate.main([str(_labelled(tmp_path)), "--records", str(records)]) == 0
    assert records.exists()


def test_main_refuses_a_directory_records_destination_before_any_paid_call(
        tmp_path, monkeypatch, isolated_env):
    """A `--records` destination that already is a directory can never be written as one
    file: accepting it used to send every paid request first and fail the write afterwards,
    losing the summary and forcing a paying re-record. Refused up front, nothing is sent."""
    (tmp_path / "records-out").mkdir()
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    with pytest.raises(SystemExit, match="--records") as refused:
        calibrate.main([str(_labelled(tmp_path)),
                        "--records", str(tmp_path / "records-out")])
    assert "directory" in str(refused.value)
    assert fake.calls == []                                    # nothing was paid for


def test_main_measures_an_unpostured_model_without_declaring_it(
        tmp_path, monkeypatch, capsys, isolated_env):
    """Calibrating is how a model earns a posture, so the harness must be able to measure one
    that has none - for this run only, without touching the serving configuration."""
    concepts = _corpus(tmp_path)
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(concepts))
    monkeypatch.setenv("SYSTEMONE_MODEL", "acme-typer-3")
    assert calibrate.main([str(_labelled(tmp_path))]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert fake.calls and fake.calls[0]["model"] == "acme-typer-3"
    assert summary["model"] == "acme-typer-3"
    assert "assumed" in summary["posture"]
    assert get_settings().systemone_calibrated_models == ""         # serving config untouched
    layer = SemanticLayer.from_settings(get_settings(), client=fake)
    assert layer is not None and not layer._postured


def test_main_refuses_to_record_without_a_key(tmp_path, monkeypatch, isolated_env):
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    with pytest.raises(SystemExit, match="TYPESAFE_API_KEY"):
        calibrate.main([str(_labelled(tmp_path))])


def test_main_refuses_an_unset_corpus(tmp_path, monkeypatch, isolated_env):
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    with pytest.raises(SystemExit, match="CONCEPTS_DIR"):
        calibrate.main([str(_labelled(tmp_path))])


def test_main_refuses_a_malformed_set_naming_the_row_not_its_content(
        tmp_path, monkeypatch, isolated_env):
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    path = tmp_path / "labelled.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in (
        {"id": "a", "question": "allocation", "expected_card_ids": ["widgets/gold"]},
        {"id": "b", "question": "QUERY-SECRET", "expected_card_ids": "widgets/gold"})) + "\n")
    with pytest.raises(SystemExit, match="row 2") as refused:
        calibrate.main([str(path)])
    assert "QUERY-SECRET" not in str(refused.value) and "widgets/" not in str(refused.value)
    assert fake.calls == []


def test_main_refuses_a_set_expecting_client_cards_without_clients_dir(
        tmp_path, monkeypatch, isolated_env):
    """A gold card under clients/ can never enter the union with client memory off, so the
    run would score it zero and report that as the model's result."""
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    path = tmp_path / "labelled.jsonl"
    path.write_text(json.dumps({"id": "a", "question": "q", "client": "acme",
                                "expected_card_ids": ["clients/acme/memory/note"]}) + "\n")
    with pytest.raises(SystemExit, match="CLIENTS_DIR"):
        calibrate.main([str(path)])


def test_main_refuses_a_clients_dir_that_serves_no_needed_client(
        tmp_path, monkeypatch, isolated_env):
    """A directory that merely exists is not a guard: CLIENTS_DIR pointed at the corpus
    root serves no `<client>/memory/` cards, so a set expecting client cards is refused
    before any request is sent - the served-clients check, not an is_dir() probe."""
    concepts = _corpus(tmp_path)
    fake = _relevance_client(lambda card: 0.9)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(concepts))
    monkeypatch.setenv("CLIENTS_DIR", str(concepts))            # wrong: the corpus root
    path = tmp_path / "labelled.jsonl"
    path.write_text(json.dumps({"id": "a", "question": "q", "client": "acme",
                                "expected_card_ids": ["clients/acme/memory/note"]}) + "\n")
    with pytest.raises(SystemExit, match="CLIENTS_DIR"):
        calibrate.main([str(path)])
    assert fake.calls == []


def test_main_runs_a_set_expecting_client_cards_when_clients_dir_serves_them(
        tmp_path, monkeypatch, capsys, isolated_env):
    concepts = _corpus(tmp_path)
    clients = tmp_path / "clients"
    _write(clients, "acme/memory/note", "Acme allocation note", "allocation",
           shareable=True, status="approved")
    fake = _relevance_client(lambda card: 0.9)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(concepts))
    monkeypatch.setenv("CLIENTS_DIR", str(clients))
    path = tmp_path / "labelled.jsonl"
    path.write_text(json.dumps({"id": "a", "question": "allocation", "client": "acme",
                                "expected_card_ids": ["clients/acme/memory/note"],
                                "split": "heldout"}) + "\n")
    assert calibrate.main([str(path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["union_recall"]["heldout"] == 1.0


def test_main_refuses_a_dead_clients_dir_when_rows_select_clients(
        tmp_path, monkeypatch, isolated_env):
    """A row that selects a client gets that client's memory cards in its union, exactly as
    serving builds it; a CLIENTS_DIR that names no directory would quietly measure unions
    without them. Refused before any request is sent, naming only the setting."""
    fake = _relevance_client(lambda card: 0.9)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    monkeypatch.setenv("CLIENTS_DIR", str(tmp_path / "missing-clients"))
    path = tmp_path / "labelled.jsonl"
    path.write_text(json.dumps({"id": "a", "question": "allocation question",
                                "client": "acme",
                                "expected_card_ids": ["widgets/gold"]}) + "\n")
    with pytest.raises(SystemExit, match="CLIENTS_DIR") as refused:
        calibrate.main([str(path)])
    assert "acme" not in str(refused.value).lower()      # no client name, only the setting
    assert fake.calls == []                              # nothing was paid for


def test_dead_clients_dir_refusal_names_rows_by_position_never_by_case_id(
        tmp_path, monkeypatch, isolated_env):
    """A case id is the set author's free text and can carry a client's name, so the refusal
    points at the rows that need client memory by their 1-based position, as check_rows
    does, and never echoes an id."""
    fake = _relevance_client(lambda card: 0.9)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    monkeypatch.setenv("CLIENTS_DIR", str(tmp_path / "missing-clients"))
    path = tmp_path / "labelled.jsonl"
    rows = [{"id": "plain-row", "question": "allocation question",
             "expected_card_ids": ["widgets/gold"]},
            {"id": "acme-memory-3", "question": "allocation question", "client": "acme",
             "expected_card_ids": ["widgets/gold"]}]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    with pytest.raises(SystemExit, match="CLIENTS_DIR") as refused:
        calibrate.main([str(path)])
    message = str(refused.value)
    assert "acme" not in message.lower()                 # not through the case id either
    assert "plain-row" not in message
    assert "(row 2)" in message                          # the row, by its position
    assert fake.calls == []                              # nothing was paid for


def test_main_warns_once_on_a_dead_clients_dir_when_no_row_needs_clients(
        tmp_path, monkeypatch, capsys, isolated_env):
    """A CLIENTS_DIR that names no directory is a dead path worth reporting even when no
    row needs client context - but the run proceeds, because the unions match serving, and
    stdout stays aggregate-only JSON."""
    fake = _relevance_client(lambda card: 0.9 if "answer" in card else 0.1)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    monkeypatch.setenv("CLIENTS_DIR", str(tmp_path / "missing-clients"))
    assert calibrate.main([str(_labelled(tmp_path))]) == 0       # rows have no client
    captured = capsys.readouterr()
    summary = json.loads(captured.out)                           # stdout is JSON only
    assert summary["queries"] == {"calibration": 2, "heldout": 2}
    assert "CLIENTS_DIR" in captured.err and "missing-clients" in captured.err


@pytest.mark.parametrize("fraction", ["0", "1", "-0.2", "1.5", "nan"])
def test_main_refuses_a_heldout_fraction_that_leaves_a_split_empty(
        tmp_path, monkeypatch, capsys, isolated_env, fraction):
    """Outside (0, 1) every unsplit row lands in one split, so the run could only ever end in
    `insufficient_data` - after paying for every judgment. It is refused before any is sent."""
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    with pytest.raises(SystemExit):
        calibrate.main([str(_labelled(tmp_path)), "--heldout-fraction", fraction])
    assert "--heldout-fraction" in capsys.readouterr().err
    assert fake.calls == []


def test_replay_needs_no_key_no_corpus_and_makes_no_call(tmp_path, capsys, isolated_env):
    path = tmp_path / "records.jsonl"
    write_records(path, {"model": "jev-1.13.0", "configured_floor": 0.5},
                  _population(40, 40, gold_score=0.9))
    assert calibrate.main(["--replay", str(path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["verdict"] == "calibrated_gain"
    assert summary["judge_wall_ms"] == "not measured"             # none was recorded


def test_main_refuses_records_combined_with_replay(tmp_path, monkeypatch, capsys,
                                                   isolated_env):
    """A `--replay` reads a records file and never writes one, so `--records` with it is a
    usage error refused before any file is read or anything is sent: the replayed private
    card ids must never land in a destination only a recording run's guard checked."""
    subprocess.run(["git", "init", "-q"], check=True)
    fake = _relevance_client(lambda card: 0.5)
    monkeypatch.setattr(calibrate, "HttpSystemOne", lambda key, timeout_s: fake)
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("CONCEPTS_DIR", str(_corpus(tmp_path)))
    with pytest.raises(SystemExit):
        # the qa-set and the old records file do not exist: the refusal must precede any
        # attempt to read either - and the destination is trackable in the repo above
        calibrate.main([str(tmp_path / "missing-set.jsonl"),
                        "--replay", str(tmp_path / "missing-old.jsonl"),
                        "--records", "records.jsonl"])
    assert "usage:" in capsys.readouterr().err             # a parser usage error
    assert not (tmp_path / "records.jsonl").exists()       # nothing was written
    assert fake.calls == []                                # nothing was sent


def test_settings_are_not_mutated_by_assuming_a_posture(isolated_env):
    s = Settings(concepts_dir="x", typesafe_api_key="k", systemone_model="acme-typer-3")
    assumed = calibrate.assume_posture(s)
    assert "acme-typer-3" in assumed.systemone_calibrated_models
    assert s.systemone_calibrated_models == ""
