"""The single place two commands read the conflict-scoring gateway from the environment.

What reaches the gateway is asserted through `complete()` rather than off the client's
attributes: the model in the posted body is the fact `hive cards memory-conflict-score` and
`hive cards pr-conflict-gate` both depend on, and it is what `docs/reference/configuration.md`
documents `CONFLICT_MODEL` as setting.
"""
import pytest

from hive.gen import llm as llm_mod
from hive.gen.scripts._gateway import gateway_llm

_DEFAULT_MODEL = "minimax/minimax-m3"


@pytest.fixture
def posted(monkeypatch):
    sent = []

    class FakeResp:
        def raise_for_status(self):
            ...

        def json(self):
            return {"choices": [{"message": {"content": "OK"}}]}

    def fake_post(url, **kw):
        sent.append(kw["json"])
        return FakeResp()

    monkeypatch.setattr(llm_mod.httpx, "post", fake_post)
    return sent


def _configured(monkeypatch, model=None):
    monkeypatch.setenv("BIFROST_BASE", "http://bifrost.invalid/v1")
    monkeypatch.setenv("BIFROST_API_KEY", "k")
    if model is None:
        monkeypatch.delenv("CONFLICT_MODEL", raising=False)
    else:
        monkeypatch.setenv("CONFLICT_MODEL", model)


def test_there_is_no_gateway_without_credentials(monkeypatch):
    monkeypatch.delenv("BIFROST_BASE", raising=False)
    monkeypatch.delenv("BIFROST_API_KEY", raising=False)
    assert gateway_llm() is None


def test_an_unset_conflict_model_scores_with_the_default(monkeypatch, posted):
    _configured(monkeypatch)
    gateway_llm().complete("s", "u")
    assert posted[0]["model"] == _DEFAULT_MODEL


def test_an_empty_conflict_model_scores_with_the_default(monkeypatch, posted):
    """`CONFLICT_MODEL=` is what an unset repository variable exports in the CI this runs in.

    `env: CONFLICT_MODEL: ${{ vars.CONFLICT_MODEL }}` with the variable unset, and
    `export CONFLICT_MODEL="$SOME_UNSET_VAR"` in a wrapper, both set the key to the empty
    string. Empty must mean unset here, the way BIFROST_BASE and BIFROST_API_KEY already
    read it, because the gateway serves no empty model: every request would fail, the
    scorer fail-safes to 1.0 and every memory PR is blocked by a verdict nothing measured.
    """
    _configured(monkeypatch, model="")
    gateway_llm().complete("s", "u")
    assert posted[0]["model"] == _DEFAULT_MODEL


def test_a_conflict_model_that_is_set_is_the_one_asked_for(monkeypatch, posted):
    _configured(monkeypatch, model="vendor/other-m1")
    gateway_llm().complete("s", "u")
    assert posted[0]["model"] == "vendor/other-m1"


def test_the_gateway_sends_temperature_zero_when_none_is_set(monkeypatch, posted):
    _configured(monkeypatch)
    monkeypatch.delenv("BIFROST_TEMPERATURE", raising=False)
    gateway_llm().complete("s", "u")
    assert posted[0]["temperature"] == 0


def test_an_empty_temperature_sends_zero(monkeypatch, posted):
    _configured(monkeypatch)
    monkeypatch.setenv("BIFROST_TEMPERATURE", "")
    gateway_llm().complete("s", "u")
    assert posted[0]["temperature"] == 0


@pytest.mark.parametrize("value", ["omit", "OMIT", " Omit "])
def test_omit_leaves_the_temperature_out_of_the_request(monkeypatch, posted, value):
    _configured(monkeypatch)
    monkeypatch.setenv("BIFROST_TEMPERATURE", value)
    gateway_llm().complete("s", "u")
    assert "temperature" not in posted[0]


def test_a_configured_temperature_reaches_the_request(monkeypatch, posted):
    _configured(monkeypatch)
    monkeypatch.setenv("BIFROST_TEMPERATURE", "0.3")
    gateway_llm().complete("s", "u")
    assert posted[0]["temperature"] == 0.3


def test_a_temperature_that_is_not_a_number_is_refused_naming_the_setting(monkeypatch):
    _configured(monkeypatch)
    monkeypatch.setenv("BIFROST_TEMPERATURE", "cold")
    with pytest.raises(SystemExit, match="BIFROST_TEMPERATURE"):
        gateway_llm()
