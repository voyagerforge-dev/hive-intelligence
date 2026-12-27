"""Unit tests for text embedding and NLI verification residents, settings, and model specs.

Uses lightweight in-memory fakes for torch and transformers so tests run fast with zero GPU
and zero network downloads.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from hive_reader import embed, models, verify
from hive_reader.settings import Settings


class _FakeTensor:
    def __init__(self, data: Any) -> None:
        self._data = data

    def to(self, _device: str) -> _FakeTensor:
        return self

    def float(self) -> _FakeTensor:
        return self

    def tolist(self) -> Any:
        return self._data

    def __getitem__(self, key: Any) -> _FakeTensor:
        # Supports hidden[:, 0] CLS pooling on a 3D nested list [batch][seq][dim].
        if isinstance(key, tuple) and len(key) == 2 and key[0] == slice(None) and key[1] == 0:
            return _FakeTensor([seq[0] for seq in self._data])
        return _FakeTensor(self._data[key])


def _install_fake_ml(
    monkeypatch: pytest.MonkeyPatch,
    *,
    embed_outputs: list[list[list[float]]] | None = None,
    verify_logits: list[list[float]] | None = None,
    id2label: dict[int | str, str] | None = None,
) -> dict[str, Any]:
    state: dict[str, Any] = {
        "empty_cache_calls": 0,
        "embed_dtype": None,
        "verify_dtype": None,
        "embed_batches": [],
        "verify_batches": [],
        "embed_max_lengths": [],
        "verify_max_lengths": [],
    }

    fake_torch = types.ModuleType("torch")
    fake_torch.float16 = "float16"  # type: ignore[attr-defined]
    fake_torch.float32 = "float32"  # type: ignore[attr-defined]

    @contextlib.contextmanager
    def inference_mode():
        yield

    fake_torch.inference_mode = inference_mode  # type: ignore[attr-defined]
    fake_cuda = types.SimpleNamespace(
        is_available=lambda: True,
        empty_cache=lambda: state.__setitem__("empty_cache_calls", state["empty_cache_calls"] + 1),
    )
    fake_torch.cuda = fake_cuda  # type: ignore[attr-defined]

    class FakeTokenizer:
        @classmethod
        def from_pretrained(cls, _source: Any, **_kwargs: Any) -> FakeTokenizer:
            return cls()

        def __call__(
            self,
            first: list[str],
            second: list[str] | None = None,
            *,
            max_length: int = 512,
            **_kwargs: Any,
        ) -> dict[str, _FakeTensor]:
            if second is None:
                state["embed_batches"].append(list(first))
                state["embed_max_lengths"].append(max_length)
            else:
                state["verify_batches"].append(list(zip(first, second, strict=True)))
                state["verify_max_lengths"].append(max_length)
            return {"input_ids": _FakeTensor([[1, 2]] * len(first))}

    class FakeAutoModel:
        def __init__(self) -> None:
            self.cursor = 0

        @classmethod
        def from_pretrained(
            cls, _source: Any, *, dtype: Any = None, **_kwargs: Any
        ) -> FakeAutoModel:
            state["embed_dtype"] = dtype
            state.setdefault("sources", []).append(_source)
            return cls()

        def to(self, _device: str) -> FakeAutoModel:
            return self

        def eval(self) -> FakeAutoModel:
            return self

        def __call__(self, *, input_ids: _FakeTensor) -> Any:
            batch_len = len(input_ids.tolist())
            rows = embed_outputs or [[[3.0, 4.0, 0.0], [9.0, 9.0, 9.0]]] * batch_len
            chunk = rows[self.cursor : self.cursor + batch_len]
            self.cursor += batch_len
            return types.SimpleNamespace(last_hidden_state=_FakeTensor(chunk))

    class FakeSeqClsModel:
        def __init__(self) -> None:
            self.cursor = 0
            self.config = types.SimpleNamespace(
                id2label=id2label or {0: "entailment", 1: "neutral", 2: "contradiction"}
            )

        @classmethod
        def from_pretrained(
            cls, _source: Any, *, dtype: Any = None, **_kwargs: Any
        ) -> FakeSeqClsModel:
            state["verify_dtype"] = dtype
            state.setdefault("sources", []).append(_source)
            return cls()

        def to(self, _device: str) -> FakeSeqClsModel:
            return self

        def eval(self) -> FakeSeqClsModel:
            return self

        def __call__(self, *, input_ids: _FakeTensor) -> Any:
            batch_len = len(input_ids.tolist())
            rows = verify_logits or [[2.0, 0.0, -1.0]] * batch_len
            chunk = rows[self.cursor : self.cursor + batch_len]
            self.cursor += batch_len
            return types.SimpleNamespace(logits=_FakeTensor(chunk))

    fake_transformers = types.ModuleType("transformers")
    fake_transformers.AutoTokenizer = FakeTokenizer  # type: ignore[attr-defined]
    fake_transformers.AutoModel = FakeAutoModel  # type: ignore[attr-defined]
    fake_transformers.AutoModelForSequenceClassification = FakeSeqClsModel  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "torch", fake_torch)
    monkeypatch.setitem(sys.modules, "transformers", fake_transformers)
    return state


def test_l2_normalize_unit_norm_and_zero_guard():
    normed = embed.l2_normalize([3.0, 4.0])
    assert math.isclose(normed[0], 0.6, rel_tol=1e-9)
    assert math.isclose(normed[1], 0.8, rel_tol=1e-9)
    assert math.isclose(math.sqrt(sum(x * x for x in normed)), 1.0, rel_tol=1e-9)
    assert embed.l2_normalize([0.0, 0.0, 0.0]) == [0.0, 0.0, 0.0]


def test_text_embedder_cls_pooling_l2_norm_batching_and_unload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    # Each item has [CLS_vector, non_cls_vector] to verify CLS token (index 0) is pooled.
    raw = [
        [[3.0, 4.0], [100.0, 0.0]],
        [[0.0, 5.0], [100.0, 0.0]],
        [[1.0, 1.0], [100.0, 0.0]],
    ]
    state = _install_fake_ml(monkeypatch, embed_outputs=raw)
    resident = embed.TextEmbedder(tmp_path, device="cuda", batch_size=2, max_length=512)
    assert resident.loaded is False

    async def run() -> dict[str, Any]:
        await resident.load()
        assert resident.loaded is True
        result = await resident.embed(["doc one", "doc two", "doc three"])
        await resident.unload()
        assert resident.loaded is False
        return result

    result = asyncio.run(run())
    assert state["embed_dtype"] == "float16"
    assert state["embed_batches"] == [["doc one", "doc two"], ["doc three"]]
    assert state["embed_max_lengths"] == [512, 512]
    assert state["empty_cache_calls"] == 1
    assert result["model"] == models.EMBED.version
    assert result["dim"] == 2
    assert len(result["embeddings"]) == 3
    assert math.isclose(result["embeddings"][0][0], 0.6, rel_tol=1e-9)
    assert math.isclose(result["embeddings"][1][1], 1.0, rel_tol=1e-9)
    for vec in result["embeddings"]:
        assert math.isclose(math.sqrt(sum(x * x for x in vec)), 1.0, rel_tol=1e-9)


def test_text_embedder_uses_fp32_on_cpu(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = _install_fake_ml(monkeypatch, embed_outputs=[[[1.0, 0.0]]])
    resident = embed.TextEmbedder(tmp_path, device="cpu")
    asyncio.run(resident.load())
    assert state["embed_dtype"] == "float32"


@pytest.mark.parametrize(
    ("id2label", "logits", "winner"),
    [
        ({0: "entailment", 1: "neutral", 2: "contradiction"}, [4.0, 0.0, -2.0], "entailment"),
        ({0: "CONTRADICTION", 1: "NEUTRAL", 2: "ENTAILMENT"}, [4.0, 0.0, -2.0], "contradiction"),
        ({"0": "Neutral", "1": "Contradiction", "2": "Entailment"}, [-1.0, 0.0, 5.0], "entailment"),
    ],
)
def test_map_nli_logits_reads_id2label_dynamically(
    id2label: dict[int | str, str],
    logits: list[float],
    winner: str,
):
    scores = verify.map_nli_logits(logits, id2label)
    assert set(scores) == {"entailment", "neutral", "contradiction"}
    assert math.isclose(sum(scores.values()), 1.0, rel_tol=1e-9)
    assert max(scores, key=lambda key: scores[key]) == winner


@pytest.mark.parametrize(
    ("id2label", "logits"),
    [
        ({0: "positive", 1: "negative"}, [1.0, 2.0]),
        ({0: "entailment", 1: "not_entailment"}, [3.0, -3.0]),
        ({"0": "NOT_ENTAILMENT", "1": "ENTAILMENT"}, [3.0, -3.0]),
        ({0: "entailment", 1: "neutral", 2: "neutral"}, [1.0, 2.0, 3.0]),
        ({0: "entail", 1: "neutral", 2: "contradiction"}, [1.0, 2.0, 3.0]),
        ({0: "entailment", 1: "neutral", 2: "contradicted"}, [1.0, 2.0, 3.0]),
    ],
)
def test_map_nli_logits_refuses_models_that_are_not_three_class_nli(
    id2label: dict[int | str, str], logits: list[float]
):
    with pytest.raises(ValueError, match="3-class"):
        verify.map_nli_logits(logits, id2label)


def test_text_verifier_batches_and_uses_model_id2label(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    # Deliberately reversed label order to prove TextVerifier never hardcodes index 0 = entailment.
    state = _install_fake_ml(
        monkeypatch,
        verify_logits=[[5.0, 0.0, -5.0], [-5.0, 0.0, 5.0], [0.0, 5.0, -5.0]],
        id2label={0: "CONTRADICTION", 1: "NEUTRAL", 2: "ENTAILMENT"},
    )
    resident = verify.TextVerifier(tmp_path, device="cuda", batch_size=2, max_length=512)

    async def run() -> dict[str, Any]:
        await resident.load()
        assert resident.loaded is True
        result = await resident.verify([("p1", "h1"), ("p2", "h2"), ("p3", "h3")])
        await resident.unload()
        assert resident.loaded is False
        return result

    result = asyncio.run(run())
    assert state["verify_dtype"] == "float16"
    assert state["verify_batches"] == [[("p1", "h1"), ("p2", "h2")], [("p3", "h3")]]
    assert state["verify_max_lengths"] == [512, 512]
    assert state["empty_cache_calls"] == 1
    assert result["model"] == models.VERIFY.version
    assert state["sources"] == [models.VERIFY.snapshot(tmp_path)]
    assert result["scores"][0]["contradiction"] > 0.98
    assert result["scores"][1]["entailment"] > 0.98
    assert result["scores"][2]["neutral"] > 0.98


def test_text_embedder_loads_only_the_pinned_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    state = _install_fake_ml(monkeypatch, embed_outputs=[[[1.0, 0.0]]])
    resident = embed.TextEmbedder(tmp_path, device="cpu")
    asyncio.run(resident.load())
    assert state["sources"] == [models.EMBED.snapshot(tmp_path)]
    assert resident.model_id == models.EMBED.version


def test_models_and_settings_register_embed_and_verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    assert [m.key for m in models.ALL] == ["clip", "layout", "paddleocr_vl", "embed", "verify"]
    assert models.EMBED.repo == "BAAI/bge-small-en-v1.5"
    assert models.VERIFY.repo == "MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli"

    for var in (
        "HIVE_READER_HUB_CACHE",
        "HIVE_READER_EMBED_NEED_MIB",
        "HIVE_READER_VERIFY_NEED_MIB",
        "HIVE_READER_IDLE_UNLOAD_SECONDS",
    ):
        monkeypatch.delenv(var, raising=False)

    defaults = Settings.from_env()
    assert defaults.idle_unload_s == 15.0
    assert defaults.hub_cache == Path("/models/hub")

    monkeypatch.setenv("HIVE_READER_HUB_CACHE", "  ")
    assert Settings.from_env().hub_cache == Path("/models/hub")

    monkeypatch.setenv("HIVE_READER_HUB_CACHE", str(tmp_path))
    monkeypatch.setenv("HIVE_READER_IDLE_UNLOAD_SECONDS", "20")
    monkeypatch.setenv("HIVE_READER_EMBED_NEED_MIB", "1234")
    monkeypatch.setenv("HIVE_READER_VERIFY_NEED_MIB", "4321")
    custom = Settings.from_env()
    assert custom.embed_need_mib == 1234
    assert custom.verify_need_mib == 4321
    assert custom.hub_cache == tmp_path
    assert custom.idle_unload_s == 20.0


def test_missing_names_every_absent_pinned_embed_and_verify_file(tmp_path: Path):
    absent = models.missing(tmp_path)
    for model in (models.EMBED, models.VERIFY):
        for name in model.files:
            assert f"{model.version}/{name}" in absent
    snapshot = models.EMBED.snapshot(tmp_path)
    snapshot.mkdir(parents=True)
    for name in models.EMBED.files:
        (snapshot / name).write_text("x")
    assert not any(item.startswith(models.EMBED.version) for item in models.missing(tmp_path))
