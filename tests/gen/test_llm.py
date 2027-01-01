from hive.gen.llm import BifrostChat, extract_json


def test_extract_json_plain():
    assert extract_json('{"a": 1}') == {"a": 1}


def test_extract_json_fenced():
    assert extract_json('```json\n{"a": 2}\n```') == {"a": 2}


def test_extract_json_garbage_returns_none():
    assert extract_json("not json") is None
    assert extract_json("") is None


def test_extract_json_strips_think_block():
    # reasoning models (minimax-m3) emit <think>…</think> before the answer;
    # the reasoning can mention braces, which must not derail extraction.
    raw = '<think>I should return {concepts}. Let me build {the} object.</think>\n{"a": 3}'
    assert extract_json(raw) == {"a": 3}


def test_extract_json_think_block_with_fenced_json():
    raw = '<think>planning {x}</think>\n```json\n{"a": 4}\n```'
    assert extract_json(raw) == {"a": 4}


def test_bifrost_retries_then_succeeds(monkeypatch):
    import httpx

    from hive.gen import llm as llm_mod

    calls = {"n": 0}

    class FakeResp:
        status_code = 200

        def raise_for_status(self): ...

        def json(self):
            return {"choices": [{"message": {"content": "OK"}}]}

    def fake_post(url, **kw):
        calls["n"] += 1
        if calls["n"] < 3:
            raise httpx.ConnectError("boom")
        return FakeResp()

    monkeypatch.setattr(llm_mod.httpx, "post", fake_post)
    monkeypatch.setattr(llm_mod.time, "sleep", lambda *_: None)
    c = llm_mod.BifrostChat("http://bf/v1", "k", "m", retries=3)
    assert c.complete("s", "u") == "OK"
    assert calls["n"] == 3


def test_bifrost_returns_none_after_exhausting_retries(monkeypatch):
    import httpx

    from hive.gen import llm as llm_mod

    def fake_post(url, **kw):
        raise httpx.ConnectError("boom")

    monkeypatch.setattr(llm_mod.httpx, "post", fake_post)
    monkeypatch.setattr(llm_mod.time, "sleep", lambda *_: None)
    c = llm_mod.BifrostChat("http://bf/v1", "k", "m", retries=2)
    assert c.complete("s", "u") is None


def test_default_user_agent_header():
    c = BifrostChat("http://x/v1", "key", "minimax-m3")
    assert c._headers["Authorization"] == "Bearer key"
    assert c._headers["User-Agent"] == "hivegen/0.1"


def test_explicit_user_agent_header():
    c = BifrostChat("http://x/v1", "key", "minimax-m3", user_agent="okf-conflict-gate")
    assert c._headers["User-Agent"] == "okf-conflict-gate"


def _posted_bodies(monkeypatch):
    from hive.gen import llm as llm_mod

    sent = []

    class FakeResp:
        def raise_for_status(self): ...

        def json(self):
            return {"choices": [{"message": {"content": "OK"}}]}

    def fake_post(url, **kw):
        sent.append(kw["json"])
        return FakeResp()

    monkeypatch.setattr(llm_mod.httpx, "post", fake_post)
    return sent


def test_bifrost_request_sends_temperature_zero_by_default(monkeypatch):
    from hive.gen.llm import BifrostChat

    sent = _posted_bodies(monkeypatch)
    assert BifrostChat("http://bf/v1", "k", "m").complete("sys", "usr") == "OK"
    assert sent == [{"model": "m", "temperature": 0,
                     "messages": [{"role": "system", "content": "sys"},
                                  {"role": "user", "content": "usr"}]}]


def test_bifrost_request_omits_temperature_when_opted_out(monkeypatch):
    """Current Claude models answer HTTP 400 to any `temperature`, so None leaves it out."""
    from hive.gen.llm import BifrostChat

    sent = _posted_bodies(monkeypatch)
    assert BifrostChat("http://bf/v1", "k", "m", temperature=None).complete("sys", "usr") == "OK"
    assert sent == [{"model": "m", "messages": [{"role": "system", "content": "sys"},
                                                 {"role": "user", "content": "usr"}]}]


def test_bifrost_request_sends_a_configured_temperature(monkeypatch):
    from hive.gen.llm import BifrostChat

    sent = _posted_bodies(monkeypatch)
    BifrostChat("http://bf/v1", "k", "m", temperature=0.3).complete("sys", "usr")
    assert sent[0]["temperature"] == 0.3
    assert sent[0]["model"] == "m"
