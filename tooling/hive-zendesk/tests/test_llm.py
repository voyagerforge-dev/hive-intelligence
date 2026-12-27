import json
from importlib import metadata

import httpx
import respx

from hivezendesk.llm import BifrostChat

BASE = "http://bifrost:8080"


@respx.mock
def test_complete_sends_bearer_and_installed_version():
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200,
            json={"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]},
        )
    )
    client = BifrostChat(BASE, "k", "test-model", retries=1)

    assert client.complete("system prompt", "user prompt") == "done"
    req = route.calls[0].request
    assert req.headers["Authorization"] == "Bearer k"
    assert req.headers["User-Agent"] == (
        f"hivezendesk/{metadata.version('vf-hive-zendesk')}"
    )


def _sent_body(**client_kw):
    route = respx.post(f"{BASE}/chat/completions").mock(
        return_value=httpx.Response(
            200, json={"choices": [{"message": {"content": "done"}, "finish_reason": "stop"}]}))
    BifrostChat(BASE, "k", "test-model", retries=1, **client_kw).complete("s", "u")
    return json.loads(route.calls[0].request.content)


@respx.mock
def test_complete_sends_temperature_zero_by_default():
    body = _sent_body()
    assert body["temperature"] == 0
    assert body["model"] == "test-model"
    assert body["max_tokens"] == 4000


@respx.mock
def test_complete_omits_temperature_when_opted_out():
    """Current Claude models answer HTTP 400 to any `temperature`, so None leaves it out."""
    body = _sent_body(temperature=None)
    assert "temperature" not in body
    assert body["model"] == "test-model"
    assert body["max_tokens"] == 4000


@respx.mock
def test_complete_sends_a_configured_temperature():
    assert _sent_body(temperature=0.4)["temperature"] == 0.4
