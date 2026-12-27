"""PaddleOCR-VL-1.6 behind vLLM, run as a child process of this service.

vLLM starts with sleep mode on. Asleep (level 1) it keeps its weights in host memory and
holds only its CUDA context on the card; waking copies the weights back in under a second.
The child listens on loopback inside the container only, and dies with the service.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx
from PIL import Image

from . import guard
from .models import PADDLEOCR_VL

log = logging.getLogger("hive_reader.vlm")

SERVED_NAME = "PaddleOCR-VL-1.6"
MODEL = PADDLEOCR_VL.version
# The largest picture a request may name: the Spotting recipe's 2048 visual tokens.
MAX_PIXELS = 2048 * 28 * 28
# Checked against the guard after every this many new characters of an answer.
_GUARD_STEP = 256


class VlmUnavailable(RuntimeError):
    """vLLM did not start, wake or answer."""


def png_data_url(image: Image.Image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


class VlmServer:
    name = "paddleocr_vl"

    def __init__(
        self,
        hub_cache: Path,
        wake_need_mib: int,
        start_need_mib: int,
        port: int,
        gpu_memory_utilization: float,
        start_timeout_s: float,
    ):
        self.path = PADDLEOCR_VL.snapshot(hub_cache)
        self.wake_need_mib = wake_need_mib
        self.start_need_mib = start_need_mib
        self.port = port
        self.gpu_memory_utilization = gpu_memory_utilization
        self.start_timeout_s = start_timeout_s
        self.url = f"http://127.0.0.1:{port}"
        self._proc: asyncio.subprocess.Process | None = None
        self._awake = False

    @property
    def loaded(self) -> bool:
        return self._awake and self._running()

    @property
    def need_mib(self) -> int:
        # Starting peaks above the awake footprint while vLLM profiles its activations
        # (4,530 MiB against 3,490 MiB on a 12 GiB GPU); waking only adds weights and cache.
        return self.wake_need_mib if self._running() else self.start_need_mib

    def _running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def command(self) -> list[str]:
        return [
            "vllm",
            "serve",
            str(self.path),
            "--served-model-name",
            SERVED_NAME,
            "--host",
            "127.0.0.1",
            "--port",
            str(self.port),
            "--gpu-memory-utilization",
            str(self.gpu_memory_utilization),
            "--max-model-len",
            "16384",
            # One picture at a time reaches vLLM (the GPU arbiter serializes requests), so
            # two sequences and an 8192-token step are enough. The reference recipe's
            # 16384-token step needs more activation memory than the 0.35 cap leaves for
            # the KV cache on a 12 GiB card, and vLLM refuses to start.
            "--max-num-seqs",
            "2",
            "--max-num-batched-tokens",
            "8192",
            # vLLM sizes its activation memory for the largest picture it may be sent, so
            # it is told the Spotting size; each request then names its own limit, and
            # vLLM listens on loopback, where this service is its only client.
            "--mm-processor-kwargs",
            json.dumps({"max_pixels": MAX_PIXELS}),
            "--trust-request-mm-kwargs",
            "--enable-sleep-mode",
            "--enforce-eager",
            "--no-enable-prefix-caching",
            "--mm-processor-cache-gb",
            "0",
            "--generation-config",
            "vllm",
            "--disable-uvicorn-access-log",
        ]

    async def _start(self) -> None:
        # The sleep and wake endpoints exist only in vLLM's development mode; the server
        # listens on loopback, so nothing outside this container can reach them.
        env = {**os.environ, "VLLM_SERVER_DEV_MODE": "1"}
        log.info("starting vLLM: %s", " ".join(self.command()))
        self._proc = await asyncio.create_subprocess_exec(*self.command(), env=env)
        deadline = time.monotonic() + self.start_timeout_s
        async with httpx.AsyncClient(base_url=self.url, timeout=5) as client:
            while time.monotonic() < deadline:
                if not self._running():
                    raise VlmUnavailable(f"vLLM exited during start with {self._proc.returncode}")
                try:
                    if (await client.get("/health")).status_code == 200:
                        self._awake = True
                        return
                except httpx.TransportError:
                    pass
                await asyncio.sleep(1)
        await self.stop()
        raise VlmUnavailable(f"vLLM did not answer /health within {self.start_timeout_s:g}s")

    async def load(self) -> None:
        if not self._running():
            self._awake = False
            await self._start()
            return
        if not self._awake:
            try:
                async with httpx.AsyncClient(base_url=self.url, timeout=60) as client:
                    (await client.post("/wake_up")).raise_for_status()
            except httpx.HTTPError as error:
                raise VlmUnavailable(f"vLLM did not wake: {error}") from error
            self._awake = True

    async def unload(self) -> None:
        if not self._running():
            self._awake = False
            return
        async with httpx.AsyncClient(base_url=self.url, timeout=60) as client:
            (await client.post("/sleep", params={"level": 1})).raise_for_status()
        self._awake = False

    async def stop(self) -> None:
        if not self._running():
            return
        assert self._proc is not None
        self._proc.terminate()
        try:
            await asyncio.wait_for(self._proc.wait(), timeout=5)
        except TimeoutError:
            self._proc.kill()
            await self._proc.wait()
        self._awake = False

    async def read(
        self,
        image: Image.Image,
        prompt: str,
        max_tokens: int,
        max_pixels: int,
    ) -> tuple[str, str]:
        """The model's answer to one picture and its finish reason: stop, length, or
        repetition when the guard cut a loop short."""
        body: dict[str, Any] = {
            "model": SERVED_NAME,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "image_url", "image_url": {"url": png_data_url(image)}},
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "stream": True,
            # Table cells and Spotting's <|LOC_n|> coordinates are special tokens, which
            # vLLM drops from the text by default.
            "skip_special_tokens": False,
            "mm_processor_kwargs": {"max_pixels": min(max_pixels, MAX_PIXELS)},
        }
        text = ""
        checked = 0
        finish = "stop"
        timeout = httpx.Timeout(600, connect=5)
        try:
            async with httpx.AsyncClient(base_url=self.url, timeout=timeout) as client:
                async with client.stream("POST", "/v1/chat/completions", json=body) as response:
                    if response.status_code != 200:
                        await response.aread()
                        raise VlmUnavailable(
                            f"vLLM answered {response.status_code}: {response.text[:300]}"
                        )
                    async for line in response.aiter_lines():
                        if not line.startswith("data: ") or line == "data: [DONE]":
                            continue
                        choice = json.loads(line[6:])["choices"][0]
                        text += (choice.get("delta") or {}).get("content") or ""
                        if choice.get("finish_reason"):
                            finish = choice["finish_reason"]
                        if len(text) - checked >= _GUARD_STEP:
                            checked = len(text)
                            if guard.repeating(text):
                                # Closing the stream makes vLLM abort the request.
                                finish = "repetition"
                                break
        except httpx.HTTPError as error:
            raise VlmUnavailable(f"vLLM did not answer: {type(error).__name__}") from error
        return text, finish
