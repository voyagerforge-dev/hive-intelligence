"""Bifrost (OpenAI-compatible) chat client + defensive JSON extraction."""
from __future__ import annotations

import json
import re
import time
from typing import Protocol

import httpx


class ChatLLM(Protocol):
    def complete(self, system: str, user: str) -> str | None: ...


_FENCE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def extract_json(text: str) -> dict | None:
    # Reasoning models (e.g. minimax/minimax-m3) wrap chain-of-thought in <think>…</think>
    # before the answer; that prose can contain braces, so strip it first.
    text = _THINK.sub("", text or "").strip()
    if not text:
        return None
    m = _FENCE.search(text)
    candidate = m.group(1) if m else text
    start, end = candidate.find("{"), candidate.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        data = json.loads(candidate[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


class BifrostChat:
    def __init__(self, base: str, api_key: str, model: str, timeout_s: int = 120,
                 retries: int = 4, backoff_s: float = 2.0,
                 user_agent: str = "hivegen/0.1",
                 temperature: float | None = 0) -> None:
        self._url = base.rstrip("/") + "/chat/completions"
        self._headers = {"Authorization": f"Bearer {api_key}", "User-Agent": user_agent}
        self._model = model
        self._timeout = timeout_s
        self._retries = max(1, retries)
        self._backoff = backoff_s
        self._temperature = temperature

    def _body(self, system: str, user: str) -> dict:
        # None leaves `temperature` out of the request: current Claude models reject the
        # field outright (HTTP 400 "`temperature` is deprecated for this model").
        body: dict = {
            "model": self._model,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
        }
        if self._temperature is not None:
            body["temperature"] = self._temperature
        return body

    def complete(self, system: str, user: str) -> str | None:
        # Retry transient transport/HTTP failures with linear backoff. Callers
        # treat None as a hard failure (e.g. assign excludes the doc), so a blip
        # must not silently look like a decision.
        for attempt in range(self._retries):
            try:
                r = httpx.post(self._url, headers=self._headers, timeout=self._timeout,
                                json=self._body(system, user))
                r.raise_for_status()
                return r.json()["choices"][0]["message"]["content"]
            except (httpx.HTTPError, KeyError, IndexError):
                if attempt + 1 >= self._retries:
                    return None
                time.sleep(self._backoff * (attempt + 1))
        return None
