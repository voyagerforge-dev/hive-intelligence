"""Specialist local ML protocols, remote reader adapters, and optional CPU ONNX backends.

The base `vf-hive-ingest` distribution stays free of ML runtimes and weights. Install the optional
`vf-hive-ingest[local-ml]` extra (`onnxruntime`, `tokenizers`, `huggingface-hub`, `numpy`) to run
`BAAI/bge-small-en-v1.5` (MIT) and `MoritzLaurer/DeBERTa-v3-xsmall-mnli-fever-anli-ling-binary`
(MIT, int8 ONNX) locally on CPU, or point at a `hive-reader` v1.1 service via `--reader-url`.

Zero-embeddings invariant: embedders return transient float vectors in RAM only; nothing here
persists vectors to disk.
"""
from __future__ import annotations

import importlib.util
import json
import math
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from hiveingest.docling import ConversionError
from hiveingest.placement.split import Embedder
from hiveingest.reader import FeatureUnavailableError, NliScore, ReaderClient

LOCAL_ML_EXTRA = "vf-hive-ingest[local-ml]"
LOCAL_ML_PACKAGES = ("onnxruntime", "tokenizers", "huggingface_hub", "numpy")

EMBEDDER_MODES = ("auto", "reader", "local-ml", "tfidf")
VERIFIER_MODES = ("auto", "reader", "local-ml", "none")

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

_ENTAILMENT_LABELS = frozenset({"entailment"})
_NEUTRAL_LABELS = frozenset({"neutral"})
_CONTRADICTION_LABELS = frozenset({"contradiction"})
_NOT_ENTAILMENT_LABELS = frozenset({"not_entailment"})


class LocalMlError(RuntimeError):
    """Base error for specialist ML backend selection or execution."""


class LocalMlUnavailable(LocalMlError):
    """A requested ML backend is unavailable or missing optional dependencies."""


@runtime_checkable
class NliVerifier(Protocol):
    """Protocol for pairwise NLI verification.

    Each score carries `entailment` and `not_entailment` probabilities. A 3-class backend also
    fills `neutral` and `contradiction`; a binary backend leaves them as `None`.
    """

    def verify(self, pairs: Sequence[tuple[str, str]]) -> list[NliScore]: ...


@dataclass(frozen=True)
class ResolvedEmbedder:
    """Result of resolving an embedder backend (`embedder=None` selects deterministic TF-IDF)."""

    embedder: Embedder | None
    label: str
    fallback_errors: tuple[type[Exception], ...] = ()


@dataclass(frozen=True)
class ResolvedVerifier:
    """Result of resolving an NLI verifier backend (`verifier=None` runs Exact-ID only)."""

    verifier: NliVerifier | None
    label: str
    note: str = ""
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
    """Map raw NLI logits into an `NliScore` using dynamic `id2label` lookup.

    A 3-class MNLI model fills `entailment`, `neutral`, `contradiction` and sets
    `not_entailment` to `neutral + contradiction`. A 2-class `entailment` / `not_entailment`
    model fills only those two fields and leaves `neutral` and `contradiction` as `None`,
    because a binary model cannot tell an unrelated pair from a contradicting one.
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
            not_entailment=neutral + contradiction,
            neutral=neutral,
            contradiction=contradiction,
        )
    if entailment is not None and not_entailment is not None and len(probs) == 2:
        return NliScore(entailment=entailment, not_entailment=not_entailment)
    raise LocalMlError(
        f"unsupported NLI id2label mapping for {len(probs)} logits: {dict(id2label)!r}"
    )


def _as_int64_matrix(rows: list[list[int]]) -> Any:
    import numpy as np

    return np.asarray(rows, dtype=np.int64)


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
    *, repo_id: str, revision: str, filename: str, local_files_only: bool = False
) -> Path:
    from huggingface_hub import hf_hub_download

    try:
        downloaded = hf_hub_download(
            repo_id=repo_id,
            filename=filename,
            revision=revision,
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
            local_files_only=self.local_files_only,
        )
        tok_path = _resolve_model_file(
            repo_id=self.model_id,
            revision=self.revision,
            filename=self.tokenizer_file,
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
                hidden = outputs[0]
                if getattr(hidden, "ndim", None) != 3:
                    raise LocalMlError(
                        "ONNX embedder output must be 3D [batch, seq, dim] token embeddings"
                    )
                rows = _to_nested_list(hidden[:, 0, :])
                if not isinstance(rows, list) or len(rows) != len(batch):
                    raise LocalMlError("ONNX embedder returned unexpected output batch size")
                for row in rows:
                    if not (isinstance(row, list) and row):
                        raise LocalMlError("ONNX embedder returned an empty embedding row")
                    embeddings.append(_l2_normalize(row))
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
            local_files_only=self.local_files_only,
        )
        tok_path = _resolve_model_file(
            repo_id=self.model_id,
            revision=self.revision,
            filename=self.tokenizer_file,
            local_files_only=self.local_files_only,
        )
        cfg_path = _resolve_model_file(
            repo_id=self.model_id,
            revision=self.revision,
            filename=self.config_file,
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


def resolve_embedder(mode: str = "auto", *, reader: ReaderClient | None = None) -> ResolvedEmbedder:
    """Resolve an embedder backend (`auto`, `reader`, `local-ml`, or `tfidf`).

    `reader` is the client built from `--reader-url`; it is `None` when no reader is configured.
    Explicit modes (`reader`, `local-ml`) fail clearly when unavailable, at resolution and at
    embed time. `auto` resolves `reader` -> `local-ml` -> deterministic `tfidf`, and its result
    names `LocalMlError` in `fallback_errors` so a backend that fails at embed time degrades to
    TF-IDF instead of aborting the plan. When a configured reader is skipped, the label says why.
    `auto` never reaches the network for local-ml weights: it uses the pinned ONNX files only if
    they are already in the Hugging Face cache. Only an explicit `local-ml` mode downloads them.
    """
    selected = mode.strip().lower()
    if selected not in EMBEDDER_MODES:
        raise LocalMlError(
            f"unknown embedder mode {mode!r}; expected one of {', '.join(EMBEDDER_MODES)}"
        )
    if selected == "tfidf":
        return ResolvedEmbedder(embedder=None, label="tfidf")

    if selected == "reader":
        if reader is None:
            raise LocalMlUnavailable("reader embedder requested but no --reader-url is configured")
        try:
            caps = reader.capabilities()
        except ConversionError as error:
            raise LocalMlUnavailable(
                f"reader embedder requested but reader capabilities failed: {error}"
            ) from error
        if not caps.unified or not caps.embed:
            raise LocalMlUnavailable(
                f"reader at {reader.shown} does not advertise the 'embed' feature"
            )
        adapter = ReaderEmbedder(reader, model_id=caps.versions.get("embed"))
        return ResolvedEmbedder(embedder=adapter, label=adapter.backend_label)

    if selected == "local-ml":
        if not local_ml_available():
            raise LocalMlUnavailable(
                f"local-ml embedder requested but optional dependencies are missing: "
                f"install {LOCAL_ML_EXTRA}"
            )
        local_emb = BgeSmallOnnxEmbedder()
        return ResolvedEmbedder(embedder=local_emb, label=local_emb.backend_label)

    # mode == "auto": reader (if configured & capable) -> local-ml (if installed) -> tfidf.
    reader_note = ""
    if reader is not None:
        try:
            auto_caps = reader.capabilities()
        except ConversionError as error:
            reader_note = f" (reader unavailable: {error})"
        else:
            if auto_caps.unified and auto_caps.embed:
                adapter = ReaderEmbedder(reader, model_id=auto_caps.versions.get("embed"))
                return ResolvedEmbedder(
                    embedder=adapter,
                    label=adapter.backend_label,
                    fallback_errors=(LocalMlError,),
                )
            reader_note = f" (reader at {reader.shown} does not advertise embed)"

    if local_ml_available():
        local_emb = BgeSmallOnnxEmbedder(local_files_only=True)
        return ResolvedEmbedder(
            embedder=local_emb,
            label=f"{local_emb.backend_label}{reader_note}",
            fallback_errors=(LocalMlError,),
        )

    return ResolvedEmbedder(embedder=None, label=f"tfidf{reader_note}")


def _local_verify_weights_cached(
    *,
    repo_id: str = DEFAULT_VERIFY_REPO,
    revision: str = DEFAULT_VERIFY_REVISION,
    filenames: Sequence[str] = (DEFAULT_VERIFY_ONNX, DEFAULT_VERIFY_TOKENIZER, DEFAULT_VERIFY_CONFIG),
) -> tuple[bool, str]:
    """Check whether all pinned local-ml verifier files are already in the Hugging Face cache."""
    for filename in filenames:
        try:
            _resolve_model_file(
                repo_id=repo_id,
                revision=revision,
                filename=filename,
                local_files_only=True,
            )
        except (LocalMlError, ImportError) as error:
            return False, f"local-ml verifier weights not cached: {error}"
    return True, ""


def resolve_verifier(mode: str = "auto", *, reader: ReaderClient | None = None) -> ResolvedVerifier:
    """Resolve an NLI verifier backend (`auto`, `reader`, `local-ml`, or `none`).

    Explicit modes (`reader`, `local-ml`) fail clearly when unavailable, with zero silent fallback.
    `auto` tries `reader` (when `--reader-url` advertises `verify`), then `local-ml` ONLY when
    optional packages are installed AND pinned ONNX weights are already cached locally
    (`local_files_only=True`, never downloading in `auto` mode), else falls back to `none`.
    """
    selected = mode.strip().lower()
    if selected not in VERIFIER_MODES:
        raise LocalMlError(
            f"unknown verifier mode {mode!r}; expected one of {', '.join(VERIFIER_MODES)}"
        )
    if selected == "none":
        return ResolvedVerifier(verifier=None, label="none")

    if selected == "reader":
        if reader is None:
            raise LocalMlUnavailable("reader verifier requested but no --reader-url is configured")
        try:
            caps = reader.capabilities()
        except ConversionError as error:
            raise LocalMlUnavailable(
                f"reader verifier requested but reader capabilities failed: {error}"
            ) from error
        if not caps.unified or not caps.verify:
            raise LocalMlUnavailable(
                f"reader at {reader.shown} does not advertise the 'verify' feature"
            )
        adapter = ReaderNliVerifier(reader, model_id=caps.versions.get("verify"))
        return ResolvedVerifier(verifier=adapter, label=adapter.backend_label)

    if selected == "local-ml":
        if not local_ml_available():
            raise LocalMlUnavailable(
                f"local-ml verifier requested but optional dependencies are missing: "
                f"install {LOCAL_ML_EXTRA}"
            )
        local_ver = DebertaXsmallOnnxVerifier(local_files_only=False)
        return ResolvedVerifier(verifier=local_ver, label=local_ver.backend_label)

    # mode == "auto": reader (if configured & capable) -> cached local-ml -> none.
    reader_note = ""
    if reader is not None:
        try:
            auto_caps = reader.capabilities()
        except ConversionError as error:
            reader_note = f"reader unavailable: {error}"
        else:
            if auto_caps.unified and auto_caps.verify:
                adapter = ReaderNliVerifier(reader, model_id=auto_caps.versions.get("verify"))
                return ResolvedVerifier(
                    verifier=adapter,
                    label=adapter.backend_label,
                    fallback_errors=(LocalMlError,),
                )
            reader_note = f"reader at {reader.shown} does not advertise verify"

    if local_ml_available():
        cached, cache_note = _local_verify_weights_cached()
        if cached:
            local_ver = DebertaXsmallOnnxVerifier(local_files_only=True)
            return ResolvedVerifier(
                verifier=local_ver,
                label=local_ver.backend_label,
                note=reader_note,
                fallback_errors=(LocalMlError, ImportError),
            )
        notes = "; ".join(part for part in (reader_note, cache_note) if part)
        return ResolvedVerifier(verifier=None, label="none", note=notes)

    return ResolvedVerifier(verifier=None, label="none", note=reader_note)
