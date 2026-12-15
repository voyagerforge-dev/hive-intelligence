"""The GPU arbiter keeps the memory rules on a shared card: the awake VLM is never
resident with CLIP or the layout model, models are released after the idle window, and
nothing loads unless the card has its memory free."""

from __future__ import annotations

import asyncio

import pytest

from hive_reader.gpu import CONFLICTS, Arbiter, GpuBusy


class Model:
    def __init__(self, name: str, need_mib: int, events: list[str]):
        self.name = name
        self.need_mib = need_mib
        self.events = events
        self._loaded = False

    @property
    def loaded(self) -> bool:
        return self._loaded

    async def load(self) -> None:
        self.events.append(f"load {self.name}")
        self._loaded = True

    async def unload(self) -> None:
        self.events.append(f"unload {self.name}")
        self._loaded = False


class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def arbiter(events: list[str], free: list[int | None], clock: Clock) -> Arbiter:
    models = [Model("clip", 900, events), Model("layout", 1100, events),
              Model("paddleocr_vl", 3200, events)]

    def free_mib() -> int | None:
        return free[0]

    return Arbiter(models, CONFLICTS, idle_s=15, wait_s=3, free_mib=free_mib, clock=clock,
                   pause_s=0)


def test_the_awake_vlm_is_never_resident_with_clip_or_layout():
    events: list[str] = []
    gate = arbiter(events, [12000], Clock())

    async def run() -> None:
        async with gate.use("clip"):
            pass
        async with gate.use("layout"):
            assert sorted(gate.resident()) == ["clip", "layout"]
        async with gate.use("paddleocr_vl"):
            assert gate.resident() == ["paddleocr_vl"]
        async with gate.use("layout"):
            assert gate.resident() == ["layout"]

    asyncio.run(run())
    assert events == [
        "load clip", "load layout",
        "unload clip", "unload layout", "load paddleocr_vl",
        "unload paddleocr_vl", "load layout",
    ]


def test_models_are_released_only_after_the_idle_window():
    events: list[str] = []
    clock = Clock()
    gate = arbiter(events, [12000], clock)

    async def run() -> None:
        async with gate.use("clip"):
            pass
        clock.now = 14.9
        await gate.reap()
        assert gate.resident() == ["clip"]
        clock.now = 15.0
        await gate.reap()
        assert gate.resident() == []

    asyncio.run(run())
    assert events == ["load clip", "unload clip"]


def test_reaping_waits_while_a_request_holds_the_card():
    events: list[str] = []
    clock = Clock()
    gate = arbiter(events, [12000], clock)

    async def run() -> None:
        async with gate.use("clip"):
            pass
        clock.now = 100
        async with gate.use("layout"):
            # Bounded, so a reap that waited for the request's lock fails instead of hanging.
            await asyncio.wait_for(gate.reap(), timeout=1)
            assert sorted(gate.resident()) == ["clip", "layout"]

    asyncio.run(run())


def test_a_model_waits_for_free_memory_then_answers_busy():
    events: list[str] = []
    clock = Clock()
    free: list[int | None] = [3100]
    gate = arbiter(events, free, clock)

    async def busy() -> None:
        async def tick() -> None:
            while True:
                await asyncio.sleep(0)
                clock.now += 1

        ticker = asyncio.create_task(tick())
        try:
            async with gate.use("paddleocr_vl"):
                pass
        finally:
            ticker.cancel()

    with pytest.raises(GpuBusy, match="3200 MiB"):
        asyncio.run(busy())
    assert events == []

    free[0] = 3200

    async def fits() -> None:
        async with gate.use("paddleocr_vl"):
            pass

    asyncio.run(fits())
    assert events == ["load paddleocr_vl"]


def test_a_card_whose_free_memory_cannot_be_read_counts_as_full():
    events: list[str] = []
    clock = Clock()
    gate = arbiter(events, [None], clock)

    async def blind() -> None:
        async def tick() -> None:
            while True:
                await asyncio.sleep(0)
                clock.now += 1

        ticker = asyncio.create_task(tick())
        try:
            async with gate.use("clip"):
                pass
        finally:
            ticker.cancel()

    with pytest.raises(GpuBusy, match="unreadable"):
        asyncio.run(blind())
    assert events == []


def test_embed_and_verify_coexist_but_conflict_with_paddleocr_vl():
    events: list[str] = []
    clock = Clock()
    models = [
        Model("clip", 900, events),
        Model("layout", 1100, events),
        Model("embed", 500, events),
        Model("verify", 850, events),
        Model("paddleocr_vl", 3200, events),
    ]
    gate = Arbiter(models, CONFLICTS, idle_s=15, wait_s=3, free_mib=lambda: 12000,
                   clock=clock, pause_s=0)

    async def run() -> None:
        async with gate.use("embed"):
            assert gate.resident() == ["embed"]
        async with gate.use("verify"):
            assert sorted(gate.resident()) == ["embed", "verify"]
        async with gate.use("paddleocr_vl"):
            assert gate.resident() == ["paddleocr_vl"]
        async with gate.use("embed"):
            assert gate.resident() == ["embed"]
        clock.now = 14.9
        await gate.reap()
        assert gate.resident() == ["embed"]
        clock.now = 15.0
        await gate.reap()
        assert gate.resident() == []

    asyncio.run(run())
    assert events == [
        "load embed",
        "load verify",
        "unload embed",
        "unload verify",
        "load paddleocr_vl",
        "unload paddleocr_vl",
        "load embed",
        "unload embed",
    ]


def test_embed_and_verify_respect_vram_thresholds():
    events: list[str] = []
    clock = Clock()
    free: list[int | None] = [600]
    models = [Model("embed", 500, events), Model("verify", 850, events)]
    gate = Arbiter(models, CONFLICTS, idle_s=15, wait_s=2, free_mib=lambda: free[0],
                   clock=clock, pause_s=0)

    async def run_embed() -> None:
        async with gate.use("embed"):
            assert gate.resident() == ["embed"]

    asyncio.run(run_embed())
    assert events == ["load embed"]

    async def run_verify_busy() -> None:
        async def tick() -> None:
            while True:
                await asyncio.sleep(0)
                clock.now += 1

        ticker = asyncio.create_task(tick())
        try:
            async with gate.use("verify"):
                pass
        finally:
            ticker.cancel()

    with pytest.raises(GpuBusy, match="850 MiB"):
        asyncio.run(run_verify_busy())
