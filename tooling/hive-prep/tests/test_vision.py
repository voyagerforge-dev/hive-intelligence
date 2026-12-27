import json

import httpx
import respx

from hiveprep.vision import QwenVisionClient, strip_think

BASE = "http://qwen.test"


def _msg(content):
    return {"choices": [{"message": {"content": content}}]}


@respx.mock
def test_describe_image_returns_markdown():
    respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_msg("## Page\n\n*Figure: a config screen*")))
    c = QwenVisionClient(base=BASE, api_key="k", model="qwen3.6-27b", timeout_s=5)
    out = c.describe_image(b"\x89PNG...", "convert this page")
    assert "Figure:" in out


def test_strip_think_unwraps_reasoning():
    assert strip_think("<think>reasoning</think>real body") == "real body"
    assert strip_think("<answer>payload</answer>") == "payload"
    assert strip_think("plain") == "plain"


def _sent_body(**client_kw):
    route = respx.post(f"{BASE}/v1/chat/completions").mock(
        return_value=httpx.Response(200, json=_msg("page")))
    QwenVisionClient(base=BASE, api_key="k", model="m", timeout_s=5,
                     **client_kw).describe_image(b"png")
    return json.loads(route.calls[0].request.content)


@respx.mock
def test_describe_image_sends_temperature_zero_by_default():
    body = _sent_body()
    assert body["temperature"] == 0.0
    assert body["model"] == "m"


@respx.mock
def test_describe_image_omits_temperature_when_opted_out():
    """Current Claude models answer HTTP 400 to any `temperature`, so None leaves it out."""
    body = _sent_body(temperature=None)
    assert "temperature" not in body
    assert body["model"] == "m"


@respx.mock
def test_describe_image_sends_a_configured_temperature():
    assert _sent_body(temperature=0.4)["temperature"] == 0.4
