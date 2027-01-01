"""The ingestion facet pass: classify a card against the closed taxonomy (Choice), stamp the
labels idempotently, and never guess a label on a weak or failed signal."""
from __future__ import annotations

import pytest

from hive.gen.classify_facets import classify_card_facets, stamp_card
from hive.gen.facet_taxonomy import FacetDimension
from hive.gen.facets import read_facets, stamp_facets_mapping
from hive.gen.systemone import SystemOnePermanent, SystemOneTransient

TAX = [FacetDimension("topic", {"rate-control": "throttling", "allocation": "assigning"})]


class FakeSystemOne:
    def __init__(self, choice, confidence, *, error=None):
        self._choice = choice
        self._confidence = confidence
        self._error = error
        self.calls: list = []

    def ask(self, state, questions, *, model):
        self.calls.append(state)
        if self._error is not None:
            raise self._error
        return {"answers": {"topic": {"type": "choice", "choice": self._choice,
                "probabilities": {key: float(key == self._choice)
                                  for key in questions["topic"]["criteria"]},
                "confidence": self._confidence}}}


def test_classify_returns_confident_label():
    out = classify_card_facets("Throttle", "how throttling works", TAX,
                               FakeSystemOne("rate-control", 0.9), model="m")
    assert out == {"topic": "rate-control"}


def test_classify_skips_low_confidence():
    assert classify_card_facets("t", "d", TAX, FakeSystemOne("rate-control", 0.3), model="m") == {}


def test_classify_skips_none_choice():
    assert classify_card_facets("t", "d", TAX, FakeSystemOne("none", 0.9), model="m") == {}


def test_classify_empty_taxonomy_is_off():
    fake = FakeSystemOne("rate-control", 0.9)
    assert classify_card_facets("t", "d", [], fake, model="m") == {}
    assert fake.calls == []                              # no taxonomy -> no call at all


def test_classify_leaves_dimension_unlabelled_on_service_error():
    out = classify_card_facets("t", "d", TAX,
                               FakeSystemOne("x", 0.9, error=SystemOneTransient("529")), model="m")
    assert out == {}                                     # never guesses on failure


def test_classify_propagates_permanent_config_error():
    with pytest.raises(SystemOnePermanent):
        classify_card_facets("t", "d", TAX,
                             FakeSystemOne("x", 0.9, error=SystemOnePermanent("401")), model="m")


def test_stamp_card_writes_a_facets_block():
    card = "---\ntitle: Throttle\ndescription: how throttling works\n---\n\nbody\n"
    out = stamp_card(card, "Throttle", "how throttling works", TAX,
                     FakeSystemOne("rate-control", 0.9), model="m")
    assert read_facets(out)["facets"] == {"topic": "rate-control"}
    assert "body" in out                                 # body preserved


def test_stamp_card_is_idempotent_and_non_destructive():
    card = "---\ntitle: T\ndescription: d\nfacets:\n  topic: curated\n---\n\nbody\n"
    out = stamp_card(card, "T", "d", TAX, FakeSystemOne("rate-control", 0.9), model="m")
    assert read_facets(out)["facets"] == {"topic": "curated"}   # curated block not overwritten


def test_stamp_facets_mapping_noop_without_facets():
    card = "---\ntitle: T\ndescription: d\n---\n\nbody\n"
    assert stamp_facets_mapping(card, {}) == card
