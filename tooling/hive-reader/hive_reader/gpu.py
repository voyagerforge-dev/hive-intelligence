"""One GPU shared by resident models and other local services: who may hold memory, and when.

A shared 12 GiB GPU also carries docling-serve (capped at about 7.6 GiB) and may carry other
workloads. hive-reader therefore keeps the awake VLM alone on the card, runs one request's GPU
work at a time, lets go of every model after an idle window, and before loading or waking a
model waits until the card has the memory it needs free - or answers 503 rather than push
another service's allocation out of memory.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from typing import Protocol

log = logging.getLogger("hive_reader.gpu")


# Reference measurements on a 12 GiB GPU: this process's CUDA context 374 MiB, CLIP 840 MiB
# above it, the layout model about 1,040 MiB after a pass, the text embedder about 350 MiB,
# the NLI verifier about 650 MiB, the sleeping vLLM 356 MiB and the awake one 3,490 MiB
# (4,530 MiB for the half minute it takes to start).
# With the VLM alone, hive-reader peaks at about 3.9 GiB, which leaves docling-serve's
# 7.6 GiB cap and its own context room on a 12 GiB card; the non-VLM residents (clip, layout,
# embed, verify) can coexist without approaching the VLM peak.
CONFLICTS: dict[str, set[str]] = {
    "paddleocr_vl": {"clip", "layout", "embed", "verify"},
    "clip": {"paddleocr_vl"},
    "layout": {"paddleocr_vl"},
    "embed": {"paddleocr_vl"},
    "verify": {"paddleocr_vl"},
}


class GpuBusy(RuntimeError):
    """The card did not have the memory free within the wait."""


class Resident(Protocol):
    """A model that is either on the card or not."""

    name: str

    @property
    def need_mib(self) -> int: ...

    @property
    def loaded(self) -> bool: ...

    async def load(self) -> None: ...

    async def unload(self) -> None: ...


class Arbiter:
    def __init__(
        self,
        models: list[Resident],
        conflicts: dict[str, set[str]],
        idle_s: float,
        wait_s: float,
        free_mib: Callable[[], int | None],
        clock: Callable[[], float] = time.monotonic,
        pause_s: float = 1.0,
    ):
        self.models = {model.name: model for model in models}
        self.conflicts = conflicts
        self.idle_s = idle_s
        self.wait_s = wait_s
        self.free_mib = free_mib
        self.clock = clock
        self.pause_s = pause_s
        self._lock = asyncio.Lock()
        self._last_used: dict[str, float] = {}

    async def _wait_free(self, model: Resident) -> None:
        deadline = self.clock() + self.wait_s
        while True:
            free = self.free_mib()
            # A card the driver cannot read counts as full: loading blind could push
            # docling-serve or another GPU workload out of memory.
            if free is not None and free >= model.need_mib:
                return
            if self.clock() >= deadline:
                seen = "the card's free memory stayed unreadable" if free is None else (
                    f"{free} MiB stayed free")
                raise GpuBusy(
                    f"{model.name} needs {model.need_mib} MiB of GPU memory free; "
                    f"{seen} for {self.wait_s:g}s"
                )
            await asyncio.sleep(self.pause_s)

    @contextlib.asynccontextmanager
    async def use(self, *names: str) -> AsyncIterator[None]:
        async with self._lock:
            for name in names:
                for other in sorted(self.conflicts.get(name, ())):
                    if other in self.models and self.models[other].loaded:
                        log.info("releasing %s before %s", other, name)
                        await self.models[other].unload()
            for name in names:
                model = self.models[name]
                if not model.loaded:
                    await self._wait_free(model)
                    log.info("loading %s", name)
                    await model.load()
            try:
                yield
            finally:
                now = self.clock()
                for name in names:
                    self._last_used[name] = now

    async def reap(self) -> None:
        """Release each model idle for the window; skipped while a request holds the card."""
        if self._lock.locked():
            return
        async with self._lock:
            now = self.clock()
            for name, model in self.models.items():
                if model.loaded and now - self._last_used.get(name, now) >= self.idle_s:
                    log.info("releasing %s after %.0fs idle", name, now - self._last_used[name])
                    try:
                        await model.unload()
                    except Exception:
                        log.exception("could not release %s", name)

    async def warm(self, name: str) -> None:
        """Start a model once and release it, so the first request does not pay its start."""
        try:
            async with self.use(name):
                pass
            async with self._lock:
                await self.models[name].unload()
        except Exception:
            log.exception("could not warm %s; the first request that needs it starts it", name)

    def resident(self) -> list[str]:
        return [name for name, model in self.models.items() if model.loaded]


def nvml_free_mib() -> Callable[[], int | None]:
    """Free memory on GPU 0 as the driver counts it, across every process and container."""
    try:
        import pynvml

        pynvml.nvmlInit()
        handle = pynvml.nvmlDeviceGetHandleByIndex(0)
    except Exception:
        log.exception("NVML is unavailable; every model load will wait and answer 503")
        return lambda: None

    def free() -> int | None:
        try:
            return int(pynvml.nvmlDeviceGetMemoryInfo(handle).free // 2**20)
        except Exception:
            log.exception("could not read the card's free memory")
            return None

    return free
