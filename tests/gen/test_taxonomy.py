import pytest

from hive.gen.load import Doc
from hive.gen.taxonomy import Concept, load_taxonomy, propose_taxonomy, write_taxonomy

# These call deprecated model stages; tests/test_deprecation.py is what asserts the warning.
pytestmark = pytest.mark.filterwarnings("ignore:hive-gen's model stages:DeprecationWarning")


class FakeLLM:
    def __init__(self, reply): self._reply = reply
    def complete(self, system, user): return self._reply


def test_propose_taxonomy_parses_concepts():
    reply = ('{"concepts": [{"id": "wave-template", "title": "Wave Template", '
             '"description": "How waving is configured", "aliases": ["waving"]}]}')
    docs = [Doc("a.md", "a.md", "wave template text")]
    concepts = propose_taxonomy(docs, FakeLLM(reply))
    assert concepts == [Concept(id="wave-template", title="Wave Template",
                                description="How waving is configured", aliases=["waving"])]


def test_taxonomy_roundtrip(tmp_path):
    concepts = [Concept(id="replenishment", title="Replenishment")]
    p = tmp_path / "taxonomy.yaml"
    write_taxonomy(p, concepts)
    assert load_taxonomy(p) == concepts


def test_propose_taxonomy_bad_reply_returns_empty():
    assert propose_taxonomy([Doc("a", "a", "x")], FakeLLM("garbage")) == []
