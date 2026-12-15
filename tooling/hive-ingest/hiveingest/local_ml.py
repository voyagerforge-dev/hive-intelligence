"""Specialist local ML protocols, remote reader adapters, and optional CPU ONNX backends.

The base `vf-hive-ingest` distribution stays free of ML runtimes and weights. Install the optional
`vf-hive-ingest[local-ml]` extra (`onnxruntime`, `tokenizers`, `huggingface-hub`, `numpy`) to run
`BAAI/bge-small-en-v1.5` (MIT) and `MoritzLaurer/DeBERTa-v3-xsmall-mnli-fever-anli-ling-binary`
(MIT, int8 ONNX) locally on CPU, or point at a `hive-reader` v1.1 service via `--reader-url` /
`HIVE_READER_URL`.

Zero-embeddings invariant: embedders return transient float vectors in RAM only; nothing here
persists vectors to disk.
"""
from __future__ import annotations

import importlib.util
import json
import math
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from hiveingest.docling import ConversionError, ConverterUnavailable
from hiveingest.placement.split import Embedder
from hiveingest.reader import Capabilities, FeatureUnavailableError, NliScore, ReaderClient

LOCAL_ML_EXTRA = "vf-hive-ingest[local-ml]"
LOCAL_ML_PACKAGES = ("onnxruntime", "tokenizers", "huggingface_hub", "numpy")

EMBEDDER_MODES = ("auto", "reader", "local-ml", "tfidf")
VERIFIER_MODES = ("auto", "reader", "local-ml")

DEFAULT_EMBED_REPO = "BAAI/bge-small-en-v1.5"
DEFAULT_EMBED_REVISION = "5c38ec7c405ec4b44b94cc5a9bb96e735b38267a"
DEFAULT_EMBED_ONNX = "onnx/model.onnx"
DEFAULT_EMBED_TOKENIZER = "tokenizer.json"

DEFAULT_VERIFY_REPO = "MoritzLaurer/DeBERTa-v3-xsmall-mnli-fever-anli-ling-binary"
DEFAULT_VERIFY_REVISION = "b80e2b3219194b8685948dedfb73d594ed088732"
DEFAULT_VERIFY_ONNX = "onnx/model_quantized.onnx"
DEFAULT_VERIFY_TOKENIZER = "tokenizer.json"
DEFAULT_VERIFY_CONFIG = "config.json"

DEFAULT_MAX_LENGTH = 512
DEFAULT_EMBED_BATCH_SIZE = 32
DEFAULT_VERIFY_BATCH_SIZE = 16

_ENTAILMENT_LABELS = frozenset({"entailment", "entail", "entailed"})
_NEUTRAL_LABELS = frozenset({"neutral"})
_CONTRADICTION_LABELS = frozenset({"contradiction", "contradict", "contradicted"})
_NOT_ENTAILMENT_LABELS = frozenset({"not_entailment", "non_entailment", "not_entailed"})


class LocalMlError(RuntimeError):
    """Base error for specialist ML backend selection or execution."""


class LocalMlUnavailable(LocalMlError):
    """A requested ML backend is unavailable or missing optional dependencies."""


@runtime_checkable
class NliVerifier(Protocol):
    """Protocol for pairwise NLI verification returning calibrated probability triples."""

    def verify(self, pairs: Sequence[tuple[str, str]]) -> list[NliScore]: ...


@dataclass(frozen=True)
class ResolvedEmbedder:
    """Result of resolving an embedder backend (`embedder=None` selects deterministic TF-IDF)."""

    embedder: Embedder | None
    label: str
    fallback_errors: tuple[type[Exception], ...] = ()


def local_ml_available() -> bool:
    """True when all packages of the optional `[local-ml]` extra are importable."""
    return all(importlib.util.find_spec(name) is not None for name in LOCAL_ML_PACKAGES)


def _l2_normalize(vector: Sequence[float]) -> list[float]:
    values = [float(x) for x in vector]
    norm = math.sqrt(sum(x * x for x in values))
    if norm <= 1e-12:
        return [0.0 for _ in values]
    inv = 1.0 / norm
    return [x * inv for x in values]


def _softmax(logits: Sequence[float]) -> list[float]:
    if not logits:
        raise LocalMlError("cannot compute softmax of an empty logit row")
    values = [float(x) for x in logits]
    top = max(values)
    exps = [math.exp(x - top) for x in values]
    total = sum(exps)
    return [value / total for value in exps]


def _normalize_label(label: str) -> str:
    return label.strip().casefold().replace("-", "_").replace(" ", "_")


def _label_for_index(id2label: Mapping[int | str, str], index: int) -> str:
    if index in id2label:
        return str(id2label[index])
    key = str(index)
    if key in id2label:
        return str(id2label[key])
    raise LocalMlError(f"model id2label is missing index {index}: {dict(id2label)!r}")


def map_nli_logits(
    logits: Sequence[float],
    id2label: Mapping[int | str, str],
) -> NliScore:
    """Map raw NLI logits into a calibrated `NliScore` using dynamic `id2label` lookup.

    Supports both 3-class MNLI (`entailment`, `neutral`, `contradiction` in any index order)
    and 2-class binary models (`entailment`, `not_entailment` in any index order).
    """
    probs = _softmax(logits)
    entailment: float | None = None
    neutral: float | None = None
    contradiction: float | None = None
    not_entailment: float | None = None

    for idx, prob in enumerate(probs):
        normalized = _normalize_label(_label_for_index(id2label, idx))
        if normalized in _ENTAILMENT_LABELS:
            entailment = prob
        elif normalized in _NEUTRAL_LABELS:
            neutral = prob
        elif normalized in _CONTRADICTION_LABELS:
            contradiction = prob
        elif normalized in _NOT_ENTAILMENT_LABELS:
            not_entailment = prob

    if entailment is not None and neutral is not None and contradiction is not None:
        return NliScore(
            entailment=entailment,
            neutral=neutral,
            contradiction=contradiction,
        )
    if entailment is not None and not_entailment is not None and len(probs) == 2:
        return NliScore(
            entailment=entailment,
            neutral=0.0,
            contradiction=not_entailment,
        )
    raise LocalMlError(
        f"unsupported NLI id2label mapping for {len(probs)} logits: {dict(id2label)!r}"
    )


def _as_int64_matrix(rows: list[list[int]]) -> Any:
    if importlib.util.find_spec("numpy") is not None:
        import numpy as np

        return np.asarray(rows, dtype=np.int64)
    return rows


def _to_nested_list(value: Any) -> Any:
    if hasattr(value, "tolist"):
        return value.tolist()
    return value


def _input_names(session: Any) -> set[str]:
    return {inp.name for inp in session.get_inputs()}


def _build_feeds(session: Any, encodings: Sequence[Any]) -> dict[str, Any]:
    names = _input_names(session)
    input_ids = [list(enc.ids) for enc in encodings]
    attention_mask = [list(enc.attention_mask) for enc in encodings]
    feeds: dict[str, Any] = {}
    if "input_ids" in names:
        feeds["input_ids"] = _as_int64_matrix(input_ids)
    if "attention_mask" in names:
        feeds["attention_mask"] = _as_int64_matrix(attention_mask)
    if "token_type_ids" in names:
        type_ids = [
            list(getattr(enc, "type_ids", None) or ([0] * len(enc.ids)))
            for enc in encodings
        ]
        feeds["token_type_ids"] = _as_int64_matrix(type_ids)
    return feeds


@contextmanager
def _local_ml_failures(what: str) -> Iterator[None]:
    try:
        yield
    except LocalMlError:
        raise
    except Exception as error:
        raise LocalMlError(f"{what} failed: {type(error).__name__}: {error}") from error


def _resolve_model_file(
    *,
    repo_id: str,
    revision: str,
    filename: str,
    model_dir: Path | None,
    cache_dir: Path | None,
    local_files_only: bool,
) -> Path:
    if model_dir is not None:
        direct = model_dir / filename
        if direct.is_file():
            return direct
        basename = model_dir / Path(filename).name
        if basename.is_file():
            return basename
        raise LocalMlUnavailable(
            f"missing {filename!r} in local model directory {str(model_dir)!r}"
        )
    from huggingface_hub import hf_hub_download

    try:
        downloaded = hf_hub_download(
            repo_id=repo_id,
            filename=filename,
            revision=revision,
            cache_dir=str(cache_dir) if cache_dir is not None else None,
            local_files_only=local_files_only,
        )
    except Exception as error:
        raise LocalMlUnavailable(
            f"could not load {repo_id} ({filename}): {type(error).__name__}: {error}"
        ) from error
    return Path(downloaded)


# -- Remote `hive-reader` adapters ---------------------------------------------------------------


class ReaderEmbedder:
    """`Embedder` backed by a remote `hive-reader` `/v1/text/embed` endpoint."""

    def __init__(self, client: ReaderClient, *, model_id: str | None = None):
        self._client = client
        self._model_id = (model_id or "").strip()

    @property
    def model_id(self) -> str:
        if self._model_id:
            return self._model_id
        try:
            caps = self._client.capabilities()
            found = caps.versions.get("embed", "").strip()
            if found:
                return found
        except ConversionError:
            pass
        return "embed"

    @property
    def backend_label(self) -> str:
        return f"reader:{self.model_id}"

    def __call__(self, texts: Sequence[str]) -> list[list[float]]:
        try:
            return self._client.embed_texts(texts)
        except FeatureUnavailableError as error:
            raise LocalMlUnavailable(str(error)) from error
        except ConversionError as error:
            raise LocalMlError(str(error)) from error


class ReaderNliVerifier:
    """`NliVerifier` backed by a remote `hive-reader` `/v1/text/verify` endpoint."""

    def __init__(self, client: ReaderClient, *, model_id: str | None = None):
        self._client = client
        self._model_id = (model_id or "").strip()

    @property
    def model_id(self) -> str:
        if self._model_id:
            return self._model_id
        try:
            caps = self._client.capabilities()
            found = caps.versions.get("verify", "").strip()
            if found:
                return found
        except ConversionError:
            pass
        return "verify"

    @property
    def backend_label(self) -> str:
        return f"reader:{self.model_id}"

    def verify(self, pairs: Sequence[tuple[str, str]]) -> list[NliScore]:
        try:
            return self._client.verify_pairs(pairs)
        except FeatureUnavailableError as error:
            raise LocalMlUnavailable(str(error)) from error
        except ConversionError as error:
            raise LocalMlError(str(error)) from error


# -- Local CPU ONNX backends (optional `[local-ml]` extra) ---------------------------------------


class BgeSmallOnnxEmbedder:
    """CPU ONNX `BAAI/bge-small-en-v1.5` embedder (CLS pooling + L2 norm, zero disk persistence)."""

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_EMBED_REPO,
        revision: str = DEFAULT_EMBED_REVISION,
        onnx_file: str = DEFAULT_EMBED_ONNX,
        tokenizer_file: str = DEFAULT_EMBED_TOKENIZER,
        model_dir: Path | None = None,
        cache_dir: Path | None = None,
        local_files_only: bool = False,
        max_length: int = DEFAULT_MAX_LENGTH,
        batch_size: int = DEFAULT_EMBED_BATCH_SIZE,
        session: Any = None,
        tokenizer: Any = None,
    ):
        self.model_id = model_id
        self.revision = revision
        self.onnx_file = onnx_file
        self.tokenizer_file = tokenizer_file
        self.model_dir = model_dir
        self.cache_dir = cache_dir
        self.local_files_only = local_files_only
        self.max_length = max_length
        self.batch_size = max(1, batch_size)
        self._session = session
        self._tokenizer = tokenizer

    @property
    def backend_label(self) -> str:
        return f"local-ml:{self.model_id}"

    def _ensure_loaded(self) -> None:
        if self._session is not None and self._tokenizer is not None:
            return
        if not local_ml_available():
            raise LocalMlUnavailable(
                f"local-ml embedder requires optional dependencies: install {LOCAL_ML_EXTRA}"
            )
        import onnxruntime as ort
        from tokenizers import Tokenizer

        onnx_path = _resolve_model_file(
            repo_id=self.model_id,
            revision=self.revision,
            filename=self.onnx_file,
            model_dir=self.model_dir,
            cache_dir=self.cache_dir,
            local_files_only=self.local_files_only,
        )
        tok_path = _resolve_model_file(
            repo_id=self.model_id,
            revision=self.revision,
            filename=self.tokenizer_file,
            model_dir=self.model_dir,
            cache_dir=self.cache_dir,
            local_files_only=self.local_files_only,
        )
        tokenizer = Tokenizer.from_file(str(tok_path))
        tokenizer.enable_truncation(max_length=self.max_length)
        pad_id = tokenizer.token_to_id("[PAD]")
        tokenizer.enable_padding(pad_id=0 if pad_id is None else pad_id, pad_token="[PAD]")
        self._tokenizer = tokenizer
        self._session = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])

    def __call__(self, texts: Sequence[str]) -> list[list[float]]:
        items = list(texts)
        if not items:
            return []
        embeddings: list[list[float]] = []
        with _local_ml_failures("local-ml embedder"):
            self._ensure_loaded()
            assert self._session is not None and self._tokenizer is not None
            for start in range(0, len(items), self.batch_size):
                batch = items[start : start + self.batch_size]
                encodings = self._tokenizer.encode_batch(batch)
                feeds = _build_feeds(self._session, encodings)
                outputs = self._session.run(None, feeds)
                raw = _to_nested_list(outputs[0])
                if not isinstance(raw, list) or len(raw) != len(batch):
                    raise LocalMlError("ONNX embedder returned unexpected output batch size")
                # Support both 3D token embeddings [batch, seq, dim] (CLS pooling at index 0)
                # and pre-pooled 2D embeddings [batch, dim].
                for row in raw:
                    if isinstance(row, list) and row and isinstance(row[0], list):
                        cls_vec = row[0]
                    elif isinstance(row, list) and row:
                        cls_vec = row
                    else:
                        raise LocalMlError("ONNX embedder returned an empty embedding row")
                    embeddings.append(_l2_normalize(cls_vec))
        return embeddings


class DebertaXsmallOnnxVerifier:
    """CPU int8 ONNX `DeBERTa-v3-xsmall` NLI verifier with dynamic `id2label` mapping."""

    def __init__(
        self,
        *,
        model_id: str = DEFAULT_VERIFY_REPO,
        revision: str = DEFAULT_VERIFY_REVISION,
        onnx_file: str = DEFAULT_VERIFY_ONNX,
        tokenizer_file: str = DEFAULT_VERIFY_TOKENIZER,
        config_file: str = DEFAULT_VERIFY_CONFIG,
        model_dir: Path | None = None,
        cache_dir: Path | None = None,
        local_files_only: bool = False,
        max_length: int = DEFAULT_MAX_LENGTH,
        batch_size: int = DEFAULT_VERIFY_BATCH_SIZE,
        session: Any = None,
        tokenizer: Any = None,
        id2label: Mapping[int | str, str] | None = None,
    ):
        self.model_id = model_id
        self.revision = revision
        self.onnx_file = onnx_file
        self.tokenizer_file = tokenizer_file
        self.config_file = config_file
        self.model_dir = model_dir
        self.cache_dir = cache_dir
        self.local_files_only = local_files_only
        self.max_length = max_length
        self.batch_size = max(1, batch_size)
        self._session = session
        self._tokenizer = tokenizer
        self._id2label: Mapping[int | str, str] | None = id2label

    @property
    def backend_label(self) -> str:
        return f"local-ml:{self.model_id}"

    def _ensure_loaded(self) -> None:
        if self._session is not None and self._tokenizer is not None and self._id2label is not None:
            return
        if not local_ml_available():
            raise LocalMlUnavailable(
                f"local-ml verifier requires optional dependencies: install {LOCAL_ML_EXTRA}"
            )
        import onnxruntime as ort
        from tokenizers import Tokenizer

        onnx_path = _resolve_model_file(
            repo_id=self.model_id,
            revision=self.revision,
            filename=self.onnx_file,
            model_dir=self.model_dir,
            cache_dir=self.cache_dir,
            local_files_only=self.local_files_only,
        )
        tok_path = _resolve_model_file(
            repo_id=self.model_id,
            revision=self.revision,
            filename=self.tokenizer_file,
            model_dir=self.model_dir,
            cache_dir=self.cache_dir,
            local_files_only=self.local_files_only,
        )
        cfg_path = _resolve_model_file(
            repo_id=self.model_id,
            revision=self.revision,
            filename=self.config_file,
            model_dir=self.model_dir,
            cache_dir=self.cache_dir,
            local_files_only=self.local_files_only,
        )
        config_data = json.loads(cfg_path.read_text(encoding="utf-8"))
        id2label = config_data.get("id2label")
        if not isinstance(id2label, Mapping) or not id2label:
            raise LocalMlError(f"model config {str(cfg_path)!r} is missing id2label")

        tokenizer = Tokenizer.from_file(str(tok_path))
        tokenizer.enable_truncation(max_length=self.max_length)
        pad_id = tokenizer.token_to_id("[PAD]")
        tokenizer.enable_padding(pad_id=0 if pad_id is None else pad_id, pad_token="[PAD]")
        self._tokenizer = tokenizer
        self._id2label = id2label
        self._session = ort.InferenceSession(str(onnx_path), providers=["CPUExecutionProvider"])

    def verify(self, pairs: Sequence[tuple[str, str]]) -> list[NliScore]:
        items = list(pairs)
        if not items:
            return []
        scores: list[NliScore] = []
        with _local_ml_failures("local-ml verifier"):
            self._ensure_loaded()
            assert (
                self._session is not None
                and self._tokenizer is not None
                and self._id2label is not None
            )
            for start in range(0, len(items), self.batch_size):
                batch = items[start : start + self.batch_size]
                encodings = self._tokenizer.encode_batch(list(batch))
                feeds = _build_feeds(self._session, encodings)
                outputs = self._session.run(None, feeds)
                logits_rows = _to_nested_list(outputs[0])
                if not isinstance(logits_rows, list) or len(logits_rows) != len(batch):
                    raise LocalMlError("ONNX verifier returned unexpected output batch size")
                for row in logits_rows:
                    scores.append(map_nli_logits(row, self._id2label))
        return scores


# -- Factory helpers -----------------------------------------------------------------------------


def _build_reader_client(
    *,
    reader: ReaderClient | None,
    reader_url: str | None,
    reader_api_key: str | None,
    reader_api_key_file: str | Path | None,
) -> ReaderClient | None:
    if reader is not None:
        return reader
    url = (reader_url if reader_url is not None else os.environ.get("HIVE_READER_URL", "")).strip()
    if not url:
        return None
    key = reader_api_key
    if key is None:
        key_file_raw = (
            str(reader_api_key_file)
            if reader_api_key_file is not None
            else os.environ.get("HIVE_READER_API_KEY_FILE", "")
        ).strip()
        if key_file_raw:
            try:
                key = Path(key_file_raw).expanduser().read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError) as error:
                raise LocalMlUnavailable(
                    f"HIVE_READER_API_KEY_FILE {key_file_raw!r} cannot be read: {error}"
                ) from error
            if not key:
                raise LocalMlUnavailable(f"HIVE_READER_API_KEY_FILE {key_file_raw!r} is empty")
    try:
        return ReaderClient(url, key)
    except ConverterUnavailable as error:
        raise LocalMlUnavailable(str(error)) from error


def resolve_embedder(
    mode: str = "auto",
    *,
    reader: ReaderClient | None = None,
    reader_url: str | None = None,
    reader_api_key: str | None = None,
    reader_api_key_file: str | Path | None = None,
    model_dir: Path | None = None,
    cache_dir: Path | None = None,
    local_files_only: bool = False,
) -> ResolvedEmbedder:
    """Resolve an embedder backend (`auto`, `reader`, `local-ml`, or `tfidf`).

    Explicit modes (`reader`, `local-ml`) fail clearly when unavailable, at resolution and at
    embed time. `auto` resolves `reader` -> `local-ml` -> deterministic `tfidf`, and its result
    names `LocalMlError` in `fallback_errors` so a backend that fails at embed time degrades to
    TF-IDF instead of aborting the plan.
    """
    selected = mode.strip().lower()
    if selected not in EMBEDDER_MODES:
        raise LocalMlError(
            f"unknown embedder mode {mode!r}; expected one of {', '.join(EMBEDDER_MODES)}"
        )
    if selected == "tfidf":
        return ResolvedEmbedder(embedder=None, label="tfidf")

    if selected == "reader":
        client = _build_reader_client(
            reader=reader,
            reader_url=reader_url,
            reader_api_key=reader_api_key,
            reader_api_key_file=reader_api_key_file,
        )
        if client is None:
            raise LocalMlUnavailable(
                "reader embedder requested but no --reader-url or HIVE_READER_URL is configured"
            )
        try:
            caps = client.capabilities()
        except ConversionError as error:
            raise LocalMlUnavailable(
                f"reader embedder requested but reader capabilities failed: {error}"
            ) from error
        if not caps.unified or not caps.embed:
            raise LocalMlUnavailable(
                f"reader at {client.shown} does not advertise the 'embed' feature"
            )
        adapter = ReaderEmbedder(client, model_id=caps.versions.get("embed"))
        return ResolvedEmbedder(embedder=adapter, label=adapter.backend_label)

    if selected == "local-ml":
        if not local_ml_available():
            raise LocalMlUnavailable(
                f"local-ml embedder requested but optional dependencies are missing: "
                f"install {LOCAL_ML_EXTRA}"
            )
        local_emb = BgeSmallOnnxEmbedder(
            model_dir=model_dir,
            cache_dir=cache_dir,
            local_files_only=local_files_only,
        )
        return ResolvedEmbedder(embedder=local_emb, label=local_emb.backend_label)

    # mode == "auto": reader (if configured & capable) -> local-ml (if installed) -> tfidf.
    reader_note = ""
    auto_client: ReaderClient | None = None
    try:
        auto_client = _build_reader_client(
            reader=reader,
            reader_url=reader_url,
            reader_api_key=reader_api_key,
            reader_api_key_file=reader_api_key_file,
        )
    except LocalMlUnavailable as error:
        reader_note = f" (reader unavailable: {error})"
    if auto_client is not None:
        try:
            auto_caps = auto_client.capabilities()
        except ConversionError as error:
            reader_note = f" (reader unavailable: {error})"
        else:
            if auto_caps.unified and auto_caps.embed:
                adapter = ReaderEmbedder(auto_client, model_id=auto_caps.versions.get("embed"))
                return ResolvedEmbedder(
                    embedder=adapter,
                    label=adapter.backend_label,
                    fallback_errors=(LocalMlError,),
                )

    if local_ml_available():
        local_emb = BgeSmallOnnxEmbedder(
            model_dir=model_dir,
            cache_dir=cache_dir,
            local_files_only=local_files_only,
        )
        return ResolvedEmbedder(
            embedder=local_emb,
            label=f"{local_emb.backend_label}{reader_note}",
            fallback_errors=(LocalMlError,),
        )

    return ResolvedEmbedder(embedder=None, label=f"tfidf{reader_note}")


def resolve_verifier(
    mode: str = "auto",
    *,
    reader: ReaderClient | None = None,
    reader_url: str | None = None,
    reader_api_key: str | None = None,
    reader_api_key_file: str | Path | None = None,
    model_dir: Path | None = None,
    cache_dir: Path | None = None,
    local_files_only: bool = False,
) -> NliVerifier | None:
    """Resolve an `NliVerifier` backend (`auto`, `reader`, or `local-ml`).

    Explicit modes (`reader`, `local-ml`) raise `LocalMlUnavailable` when unavailable; `auto`
    resolves `reader` -> `local-ml` -> `None`.
    """
    selected = mode.strip().lower()
    if selected not in VERIFIER_MODES:
        raise LocalMlError(
            f"unknown verifier mode {mode!r}; expected one of {', '.join(VERIFIER_MODES)}"
        )

    if selected == "reader":
        client = _build_reader_client(
            reader=reader,
            reader_url=reader_url,
            reader_api_key=reader_api_key,
            reader_api_key_file=reader_api_key_file,
        )
        if client is None:
            raise LocalMlUnavailable(
                "reader verifier requested but no --reader-url or HIVE_READER_URL is configured"
            )
        try:
            caps = client.capabilities()
        except ConversionError as error:
            raise LocalMlUnavailable(
                f"reader verifier requested but reader capabilities failed: {error}"
            ) from error
        if not caps.unified or not caps.verify:
            raise LocalMlUnavailable(
                f"reader at {client.shown} does not advertise the 'verify' feature"
            )
        return ReaderNliVerifier(client, model_id=caps.versions.get("verify"))

    if selected == "local-ml":
        if not local_ml_available():
            raise LocalMlUnavailable(
                f"local-ml verifier requested but optional dependencies are missing: "
                f"install {LOCAL_ML_EXTRA}"
            )
        return DebertaXsmallOnnxVerifier(
            model_dir=model_dir,
            cache_dir=cache_dir,
            local_files_only=local_files_only,
        )

    # mode == "auto": reader (if configured & capable) -> local-ml (if installed) -> None.
    try:
        client = _build_reader_client(
            reader=reader,
            reader_url=reader_url,
            reader_api_key=reader_api_key,
            reader_api_key_file=reader_api_key_file,
        )
    except LocalMlUnavailable:
        client = None
    if client is not None:
        auto_caps: Capabilities | None = None
        try:
            auto_caps = client.capabilities()
        except ConversionError:
            auto_caps = None
        if auto_caps is not None and auto_caps.unified and auto_caps.verify:
            return ReaderNliVerifier(client, model_id=auto_caps.versions.get("verify"))

    if local_ml_available():
        return DebertaXsmallOnnxVerifier(
            model_dir=model_dir,
            cache_dir=cache_dir,
            local_files_only=local_files_only,
        )

    return None
