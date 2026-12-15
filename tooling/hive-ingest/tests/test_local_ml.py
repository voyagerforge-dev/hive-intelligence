"""Unit and integration tests for `hiveingest.local_ml` and `plan-splits --embedder`.

Mocks HTTP and ONNX Runtime sessions so every test runs fast, offline, and without downloading
model weights or requiring the optional `[local-ml]` packages.
"""
from __future__ import annotations

import contextlib
import json
import math
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from hiveingest import local_ml
from hiveingest.cli import main
from hiveingest.jobs import JobStore
from hiveingest.placement.split import Embedder
from hiveingest.reader import NliScore, ReaderClient
from tests import corpusbuild as c
from tests.test_server import drive
from tests.test_split import _has_float_list, _synthetic_topics, _write_doc_record


class _FakeEncoding:
    def __init__(self, ids: list[int], mask: list[int] | None = None, types: list[int] | None = None):
        self.ids = ids
        self.attention_mask = mask or [1] * len(ids)
        self.type_ids = types or [0] * len(ids)


class _FakeTokenizer:
    def __init__(self) -> None:
        self.seen: list[Any] = []

    def encode_batch(self, items: list[Any]) -> list[_FakeEncoding]:
        self.seen.append(list(items))
        return [_FakeEncoding([101, idx + 1, 102], [1, 1, 1], [0, 0, 1]) for idx in range(len(items))]


class _FakeOnnxSession:
    def __init__(
        self,
        input_names: list[str],
        outputs_by_call: list[Any],
    ) -> None:
        self._inputs = [SimpleNamespace(name=name) for name in input_names]
        self._outputs = list(outputs_by_call)
        self.feeds: list[dict[str, Any]] = []
        self._cursor = 0

    def get_inputs(self) -> list[Any]:
        return self._inputs

    def run(self, _output_names: Any, feeds: dict[str, Any]) -> list[Any]:
        self.feeds.append(feeds)
        out = self._outputs[self._cursor]
        self._cursor += 1
        return [out]


def _reader_transport(
    *,
    embed: bool = True,
    verify: bool = True,
    embed_404: bool = False,
    verify_404: bool = False,
    status_caps: int = 200,
) -> tuple[httpx.MockTransport, list[str]]:
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/capabilities":
            if status_caps != 200:
                return httpx.Response(status_caps, text="error")
            return httpx.Response(
                200,
                json={
                    "api_version": "1",
                    "features": {
                        "docling": True,
                        "clip": True,
                        "paddleocr_vl": True,
                        "embed": embed,
                        "verify": verify,
                    },
                    "versions": {
                        "docling": "2.156.0",
                        "clip": "clip@test",
                        "paddleocr_vl": "vlm@test",
                        "layout": "layout@test",
                        "embed": "BAAI/bge-small-en-v1.5@test" if embed else None,
                        "verify": "MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli@test"
                        if verify
                        else None,
                    },
                    "device": "cuda:0",
                },
            )
        if request.url.path == "/v1/text/embed":
            if embed_404:
                return httpx.Response(404)
            texts = json.loads(request.content)["texts"]
            return httpx.Response(
                200,
                json={
                    "model": "BAAI/bge-small-en-v1.5@test",
                    "dim": 3,
                    "embeddings": [[1.0, 0.0, 0.0] for _ in texts],
                },
            )
        if request.url.path == "/v1/text/verify":
            if verify_404:
                return httpx.Response(404)
            pairs = json.loads(request.content)["pairs"]
            return httpx.Response(
                200,
                json={
                    "model": "MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli@test",
                    "scores": [
                        {"entailment": 0.92, "neutral": 0.05, "contradiction": 0.03}
                        for _ in pairs
                    ],
                },
            )
        return httpx.Response(404)

    return httpx.MockTransport(handler), paths


# -- Protocols, Reader adapters, and ONNX backends ------------------------------------------------


def test_implementations_satisfy_embedder_and_verifier_protocols():
    transport, _ = _reader_transport()
    client = ReaderClient("http://reader.invalid", transport=transport)
    assert isinstance(local_ml.ReaderEmbedder(client), Embedder)
    assert isinstance(local_ml.BgeSmallOnnxEmbedder(), Embedder)
    assert isinstance(local_ml.ReaderNliVerifier(client), local_ml.NliVerifier)
    assert isinstance(local_ml.DebertaXsmallOnnxVerifier(), local_ml.NliVerifier)


def test_reader_embedder_and_verifier_adapters():
    transport, paths = _reader_transport()
    client = ReaderClient("http://reader.invalid", transport=transport)
    emb = local_ml.ReaderEmbedder(client)
    ver = local_ml.ReaderNliVerifier(client)

    assert emb.backend_label == "reader:BAAI/bge-small-en-v1.5@test"
    assert ver.backend_label == "reader:MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli@test"
    assert emb(["alpha", "beta"]) == [[1.0, 0.0, 0.0], [1.0, 0.0, 0.0]]
    assert ver.verify([("premise", "hypothesis")]) == [
        NliScore(entailment=0.92, neutral=0.05, contradiction=0.03)
    ]
    assert "/v1/text/embed" in paths and "/v1/text/verify" in paths

    t404, _ = _reader_transport(embed=True, verify=True, embed_404=True, verify_404=True)
    client404 = ReaderClient("http://reader.invalid", transport=t404)
    with pytest.raises(local_ml.LocalMlUnavailable, match="HTTP 404"):
        local_ml.ReaderEmbedder(client404)(["alpha"])
    with pytest.raises(local_ml.LocalMlUnavailable, match="HTTP 404"):
        local_ml.ReaderNliVerifier(client404).verify([("p", "h")])


def test_bge_small_onnx_embedder_cls_pooling_l2_norm_and_batching():
    tok = _FakeTokenizer()
    # Batch 1: 3D [batch=2, seq=2, dim=2]; Batch 2: 2D pre-pooled [batch=1, dim=2].
    session = _FakeOnnxSession(
        ["input_ids", "attention_mask", "token_type_ids"],
        outputs_by_call=[
            [[[3.0, 4.0], [99.0, 99.0]], [[0.0, 0.0], [10.0, 10.0]]],
            [[0.0, 5.0]],
        ],
    )
    emb = local_ml.BgeSmallOnnxEmbedder(batch_size=2, session=session, tokenizer=tok)

    vectors = emb(["first", "second", "third"])
    assert tok.seen == [["first", "second"], ["third"]]
    assert len(session.feeds) == 2
    assert set(session.feeds[0]) == {"input_ids", "attention_mask", "token_type_ids"}
    assert math.isclose(vectors[0][0], 0.6, rel_tol=1e-9)
    assert math.isclose(vectors[0][1], 0.8, rel_tol=1e-9)
    assert vectors[1] == [0.0, 0.0]
    assert vectors[2] == [0.0, 1.0]
    assert emb([]) == []


def test_deberta_xsmall_onnx_verifier_supports_binary_and_3class_id2label():
    # Binary 2-class model (`MoritzLaurer/DeBERTa-v3-xsmall-mnli-fever-anli-ling-binary`).
    tok_bin = _FakeTokenizer()
    sess_bin = _FakeOnnxSession(
        ["input_ids", "attention_mask"],
        outputs_by_call=[[[4.0, -4.0], [-4.0, 4.0]]],
    )
    ver_bin = local_ml.DebertaXsmallOnnxVerifier(
        batch_size=2,
        session=sess_bin,
        tokenizer=tok_bin,
        id2label={"0": "entailment", "1": "not_entailment"},
    )
    scores_bin = ver_bin.verify([("p1", "h1"), ("p2", "h2")])
    assert "token_type_ids" not in sess_bin.feeds[0]
    assert tok_bin.seen == [[("p1", "h1"), ("p2", "h2")]]
    assert scores_bin[0].entailment > 0.99 and scores_bin[0].neutral == 0.0
    assert scores_bin[1].contradiction > 0.99 and scores_bin[1].neutral == 0.0
    assert math.isclose(
        scores_bin[0].entailment + scores_bin[0].neutral + scores_bin[0].contradiction,
        1.0,
        rel_tol=1e-9,
    )

    # 3-class MNLI model with reversed label order.
    tok_3 = _FakeTokenizer()
    sess_3 = _FakeOnnxSession(
        ["input_ids", "attention_mask"],
        outputs_by_call=[[[5.0, 0.0, -5.0]], [[0.0, 5.0, -5.0]]],
    )
    ver_3 = local_ml.DebertaXsmallOnnxVerifier(
        batch_size=1,
        session=sess_3,
        tokenizer=tok_3,
        id2label={0: "CONTRADICTION", 1: "NEUTRAL", 2: "ENTAILMENT"},
    )
    scores_3 = ver_3.verify([("p1", "h1"), ("p2", "h2")])
    assert scores_3[0].contradiction > 0.98
    assert scores_3[1].neutral > 0.98
    assert ver_3.verify([]) == []


def test_onnx_backends_refuse_clearly_when_local_ml_extra_is_missing(monkeypatch):
    monkeypatch.setattr(local_ml, "local_ml_available", lambda: False)
    with pytest.raises(local_ml.LocalMlUnavailable, match=r"vf-hive-ingest\[local-ml\]"):
        local_ml.BgeSmallOnnxEmbedder()(["alpha"])
    with pytest.raises(local_ml.LocalMlUnavailable, match=r"vf-hive-ingest\[local-ml\]"):
        local_ml.DebertaXsmallOnnxVerifier().verify([("p", "h")])


class _ExplodingSession(_FakeOnnxSession):
    def run(self, _output_names: Any, feeds: dict[str, Any]) -> list[Any]:
        raise RuntimeError("onnxruntime blew up")


def test_onnx_backends_report_every_runtime_failure_as_local_ml_error():
    session = _ExplodingSession(["input_ids", "attention_mask"], outputs_by_call=[])
    with pytest.raises(local_ml.LocalMlError, match="RuntimeError: onnxruntime blew up"):
        local_ml.BgeSmallOnnxEmbedder(session=session, tokenizer=_FakeTokenizer())(["alpha"])
    with pytest.raises(local_ml.LocalMlError, match="RuntimeError: onnxruntime blew up"):
        local_ml.DebertaXsmallOnnxVerifier(
            session=session, tokenizer=_FakeTokenizer(), id2label={0: "entailment", 1: "neutral", 2: "contradiction"}
        ).verify([("p", "h")])


def test_onnx_backends_report_loader_failures_as_local_ml_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(local_ml, "local_ml_available", lambda: True)
    (tmp_path / "model.onnx").write_bytes(b"not a model")
    (tmp_path / "tokenizer.json").write_text("not json", encoding="utf-8")
    (tmp_path / "config.json").write_text("not json", encoding="utf-8")
    with pytest.raises(local_ml.LocalMlError):
        local_ml.BgeSmallOnnxEmbedder(model_dir=tmp_path)(["alpha"])
    with pytest.raises(local_ml.LocalMlError):
        local_ml.DebertaXsmallOnnxVerifier(model_dir=tmp_path).verify([("p", "h")])


# -- Resolution fallback chain & explicit-mode refusal --------------------------------------------


def test_resolve_embedder_fallback_chain_and_explicit_refusals(monkeypatch):
    monkeypatch.delenv("HIVE_READER_URL", raising=False)
    monkeypatch.delenv("HIVE_READER_API_KEY_FILE", raising=False)

    # 1. Auto prefers reader when reader advertises embed.
    t_yes, _ = _reader_transport(embed=True)
    client_yes = ReaderClient("http://reader.invalid", transport=t_yes)
    monkeypatch.setattr(local_ml, "local_ml_available", lambda: True)
    resolved = local_ml.resolve_embedder("auto", reader=client_yes)
    assert isinstance(resolved.embedder, local_ml.ReaderEmbedder)
    assert resolved.label == "reader:BAAI/bge-small-en-v1.5@test"

    # 2. Auto falls back to local-ml when reader lacks embed (v1.0) and local-ml is installed.
    t_v10, _ = _reader_transport(embed=False)
    client_v10 = ReaderClient("http://reader.invalid", transport=t_v10)
    resolved_local = local_ml.resolve_embedder("auto", reader=client_v10)
    assert isinstance(resolved_local.embedder, local_ml.BgeSmallOnnxEmbedder)
    assert resolved_local.label == f"local-ml:{local_ml.DEFAULT_EMBED_REPO}"

    # 3. Auto falls back to tfidf when neither reader nor local-ml is available.
    monkeypatch.setattr(local_ml, "local_ml_available", lambda: False)
    resolved_tfidf = local_ml.resolve_embedder("auto", reader=client_v10)
    assert resolved_tfidf.embedder is None
    assert resolved_tfidf.label == "tfidf"

    # 4. Explicit tfidf skips reader even when reader is capable.
    forced_tfidf = local_ml.resolve_embedder("tfidf", reader=client_yes)
    assert forced_tfidf.embedder is None and forced_tfidf.label == "tfidf"

    # 5. Explicit reader refuses when missing or unsupported (zero silent fallback).
    with pytest.raises(local_ml.LocalMlUnavailable, match="HIVE_READER_URL"):
        local_ml.resolve_embedder("reader")
    with pytest.raises(local_ml.LocalMlUnavailable, match="does not advertise the 'embed'"):
        local_ml.resolve_embedder("reader", reader=client_v10)

    # 6. Explicit local-ml refuses when extra is missing (zero silent fallback).
    with pytest.raises(local_ml.LocalMlUnavailable, match=r"vf-hive-ingest\[local-ml\]"):
        local_ml.resolve_embedder("local-ml")

    # 7. Unknown mode is refused.
    with pytest.raises(local_ml.LocalMlError, match="unknown embedder mode"):
        local_ml.resolve_embedder("bogus")


def test_resolve_verifier_fallback_chain_and_explicit_refusals(monkeypatch):
    monkeypatch.delenv("HIVE_READER_URL", raising=False)
    monkeypatch.delenv("HIVE_READER_API_KEY_FILE", raising=False)

    t_yes, _ = _reader_transport(verify=True)
    client_yes = ReaderClient("http://reader.invalid", transport=t_yes)
    t_no, _ = _reader_transport(verify=False)
    client_no = ReaderClient("http://reader.invalid", transport=t_no)

    monkeypatch.setattr(local_ml, "local_ml_available", lambda: True)
    assert isinstance(local_ml.resolve_verifier("auto", reader=client_yes), local_ml.ReaderNliVerifier)
    assert isinstance(
        local_ml.resolve_verifier("auto", reader=client_no), local_ml.DebertaXsmallOnnxVerifier
    )

    monkeypatch.setattr(local_ml, "local_ml_available", lambda: False)
    assert local_ml.resolve_verifier("auto", reader=client_no) is None

    with pytest.raises(local_ml.LocalMlUnavailable, match="HIVE_READER_URL"):
        local_ml.resolve_verifier("reader")
    with pytest.raises(local_ml.LocalMlUnavailable, match="does not advertise the 'verify'"):
        local_ml.resolve_verifier("reader", reader=client_no)
    with pytest.raises(local_ml.LocalMlUnavailable, match=r"vf-hive-ingest\[local-ml\]"):
        local_ml.resolve_verifier("local-ml")
    with pytest.raises(local_ml.LocalMlError, match="unknown verifier mode"):
        local_ml.resolve_verifier("bogus")


def test_auto_embedder_label_says_why_the_configured_reader_was_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv("HIVE_READER_URL", raising=False)
    monkeypatch.delenv("HIVE_READER_API_KEY_FILE", raising=False)
    down, _ = _reader_transport(status_caps=503)
    client_down = ReaderClient("http://reader.invalid", transport=down)

    monkeypatch.setattr(local_ml, "local_ml_available", lambda: False)
    resolved = local_ml.resolve_embedder("auto", reader=client_down)
    assert resolved.embedder is None
    assert resolved.label.startswith("tfidf (reader unavailable: ")
    assert "503" in resolved.label

    monkeypatch.setattr(local_ml, "local_ml_available", lambda: True)
    resolved_local = local_ml.resolve_embedder("auto", reader=client_down)
    assert isinstance(resolved_local.embedder, local_ml.BgeSmallOnnxEmbedder)
    assert resolved_local.label.startswith(f"local-ml:{local_ml.DEFAULT_EMBED_REPO} (reader unavailable: ")

    missing_key = tmp_path / "no-such-key"
    resolved_key = local_ml.resolve_embedder(
        "auto", reader_url="http://reader.invalid", reader_api_key_file=missing_key
    )
    assert "reader unavailable" in resolved_key.label
    assert "cannot be read" in resolved_key.label


# -- End-to-end `plan-splits --embedder` (CLI + MCP) & zero-embeddings-on-disk invariant ----------


@contextlib.contextmanager
def _fake_reader_http_server(*, embed_enabled: bool = True, embed_busy: bool = False):
    embed_calls: list[list[str]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _format: str, *_args: Any) -> None:
            return

        def _send_json(self, status: int, body: dict[str, Any]) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/capabilities":
                self._send_json(
                    200,
                    {
                        "api_version": "1",
                        "features": {
                            "docling": True,
                            "clip": True,
                            "paddleocr_vl": True,
                            "embed": embed_enabled,
                            "verify": False,
                        },
                        "versions": {
                            "docling": "2.156.0",
                            "clip": "clip@test",
                            "paddleocr_vl": "vlm@test",
                            "layout": "layout@test",
                            "embed": "BAAI/bge-small-en-v1.5@test" if embed_enabled else None,
                            "verify": None,
                        },
                        "device": "cuda:0",
                    },
                )
                return
            self._send_json(404, {"detail": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if self.path == "/v1/text/embed" and embed_enabled:
                texts = payload["texts"]
                embed_calls.append(list(texts))
                if embed_busy:
                    self._send_json(503, {"detail": "embed needs 500 MiB"})
                    return
                # Deterministic topic-aligned unit vectors for synthetic billing/alerting/caching docs.
                vectors: list[list[float]] = []
                for text in texts:
                    lower = text.casefold()
                    if "invoice" in lower or "billing" in lower:
                        vectors.append([1.0, 0.0, 0.0])
                    elif "webhook" in lower or "alerting" in lower:
                        vectors.append([0.0, 1.0, 0.0])
                    else:
                        vectors.append([0.0, 0.0, 1.0])
                self._send_json(
                    200,
                    {
                        "model": "BAAI/bge-small-en-v1.5@test",
                        "dim": 3,
                        "embeddings": vectors,
                    },
                )
                return
            self._send_json(404, {"detail": "not found"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host, port = server.server_address
        yield f"http://{host}:{port}", embed_calls
    finally:
        server.shutdown()
        server.server_close()


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _build_over_cap_corpus(root: Path) -> None:
    cites = [
        _write_doc_record(
            root / "sources" / "widgets",
            doc.record,
            "v1",
            doc.title,
            doc.text(),
        )
        for doc in _synthetic_topics()
    ]
    c.card(
        root,
        "widgets/mega-topic",
        "Concept citing fifteen substantive documents across three topics.",
        title="Mega Topic",
        product="widgets",
        sources=[{"kind": "record", "ref": cite} for cite in cites],
    )


def test_plan_splits_cli_and_mcp_use_reader_embedder_fallback_and_persist_zero_embeddings(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("HIVE_READER_URL", raising=False)
    monkeypatch.delenv("HIVE_READER_API_KEY_FILE", raising=False)
    monkeypatch.setattr(local_ml, "local_ml_available", lambda: False)

    store = JobStore(tmp_path / "jobs")
    root = tmp_path / "corpus"
    _build_over_cap_corpus(root)
    before_corpus = _snapshot_tree(root)

    jobs = ["--jobs-dir", str(store.directory)]

    with _fake_reader_http_server(embed_enabled=True) as (url, embed_calls):
        # CLI auto picks reader and uses embedder_ward, writing nothing to disk.
        assert main([*jobs, "--reader-url", url, "plan-splits", str(root), "--scope", "widgets"]) == 0
        auto_out = json.loads(capsys.readouterr().out)
        assert auto_out["embedder"] == "reader:BAAI/bge-small-en-v1.5@test"
        assert auto_out["fan_in_exceeded"] is True
        assert auto_out["plans"][0]["method"] == "embedder_ward"
        assert len(auto_out["plans"][0]["children"]) == 3
        assert all(ch["document_count"] == 5 for ch in auto_out["plans"][0]["children"])
        assert not _has_float_list(auto_out)
        assert len(embed_calls) == 1

        # CLI --embedder tfidf skips the reader completely.
        assert (
            main([
                *jobs, "--reader-url", url, "plan-splits", str(root),
                "--scope", "widgets", "--embedder", "tfidf",
            ])
            == 0
        )
        tfidf_out = json.loads(capsys.readouterr().out)
        assert tfidf_out["embedder"] == "tfidf"
        assert tfidf_out["plans"][0]["method"] == "tfidf_ward"
        assert len(embed_calls) == 1

        # HIVE_READER_URL env var is also honored in auto mode.
        monkeypatch.setenv("HIVE_READER_URL", url)
        assert main([*jobs, "plan-splits", str(root), "--scope", "widgets"]) == 0
        env_out = json.loads(capsys.readouterr().out)
        assert env_out["embedder"] == "reader:BAAI/bge-small-en-v1.5@test"
        assert len(embed_calls) == 2
        monkeypatch.delenv("HIVE_READER_URL", raising=False)

        # MCP `plan_splits` with `--reader-url` uses the reader and respects `embedder`.
        _, (mcp_auto, mcp_tfidf) = drive(
            store.directory,
            [
                ("plan_splits", {"corpus": str(root), "scope": "widgets"}),
                ("plan_splits", {"corpus": str(root), "scope": "widgets", "embedder": "tfidf"}),
            ],
            "--reader-url",
            url,
        )
        assert mcp_auto == auto_out
        assert mcp_tfidf == tfidf_out

    # Explicit `--embedder reader` fails when no reader is configured or server is v1.0.
    assert main([*jobs, "plan-splits", str(root), "--embedder", "reader"]) == 1
    assert "HIVE_READER_URL" in capsys.readouterr().err

    with _fake_reader_http_server(embed_enabled=False) as (v10_url, _):
        assert (
            main([*jobs, "--reader-url", v10_url, "plan-splits", str(root), "--embedder", "reader"])
            == 1
        )
        assert "embed" in capsys.readouterr().err

        # Auto falls back cleanly to tfidf against a v1.0 reader.
        assert main([*jobs, "--reader-url", v10_url, "plan-splits", str(root)]) == 0
        v10_auto = json.loads(capsys.readouterr().out)
        assert v10_auto["embedder"] == "tfidf"
        assert v10_auto["plans"][0]["method"] == "tfidf_ward"

    # Explicit `--embedder local-ml` fails clearly when extra is uninstalled.
    assert main([*jobs, "plan-splits", str(root), "--embedder", "local-ml"]) == 1
    assert "vf-hive-ingest[local-ml]" in capsys.readouterr().err

    # Corpus and jobs directory remain untouched (zero embeddings persisted anywhere on disk).
    assert _snapshot_tree(root) == before_corpus
    assert _snapshot_tree(store.directory) == {}


def test_plan_splits_auto_falls_back_to_tfidf_when_backend_fails_at_embed_time(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("HIVE_READER_URL", raising=False)
    monkeypatch.delenv("HIVE_READER_API_KEY_FILE", raising=False)
    monkeypatch.setattr(local_ml, "local_ml_available", lambda: False)
    store = JobStore(tmp_path / "jobs")
    root = tmp_path / "corpus"
    _build_over_cap_corpus(root)
    jobs = ["--jobs-dir", str(store.directory)]

    with _fake_reader_http_server(embed_enabled=True, embed_busy=True) as (url, embed_calls):
        # The reader advertises `embed` but answers 503: auto degrades to TF-IDF, loudly labelled.
        assert main([*jobs, "--reader-url", url, "plan-splits", str(root), "--scope", "widgets"]) == 0
        auto_out = json.loads(capsys.readouterr().out)
        assert len(embed_calls) == 1
        assert auto_out["embedder"].startswith("tfidf (fell back from reader:")
        assert auto_out["plans"][0]["method"] == "tfidf_ward"
        assert len(auto_out["plans"][0]["children"]) == 3

        _, (mcp_auto,) = drive(
            store.directory,
            [("plan_splits", {"corpus": str(root), "scope": "widgets"})],
            "--reader-url",
            url,
        )
        assert mcp_auto == auto_out

        # The explicit `reader` mode keeps failing loudly instead of degrading.
        assert (
            main([
                *jobs, "--reader-url", url, "plan-splits", str(root),
                "--scope", "widgets", "--embedder", "reader",
            ])
            == 1
        )
        assert capsys.readouterr().err


def test_plan_splits_auto_local_ml_load_failure_falls_back_to_tfidf(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("HIVE_READER_URL", raising=False)
    monkeypatch.delenv("HIVE_READER_API_KEY_FILE", raising=False)
    monkeypatch.setattr(local_ml, "local_ml_available", lambda: True)

    def offline(self: Any) -> None:
        raise local_ml.LocalMlUnavailable("model download failed: offline")

    monkeypatch.setattr(local_ml.BgeSmallOnnxEmbedder, "_ensure_loaded", offline)
    store = JobStore(tmp_path / "jobs")
    root = tmp_path / "corpus"
    _build_over_cap_corpus(root)
    jobs = ["--jobs-dir", str(store.directory)]

    assert main([*jobs, "plan-splits", str(root), "--scope", "widgets"]) == 0
    auto_out = json.loads(capsys.readouterr().out)
    assert auto_out["embedder"].startswith("tfidf (fell back from ")
    assert "offline" in auto_out["embedder"]
    assert auto_out["plans"][0]["method"] == "tfidf_ward"

    assert main([*jobs, "plan-splits", str(root), "--scope", "widgets", "--embedder", "local-ml"]) == 1
    assert "offline" in capsys.readouterr().err


def test_plan_splits_auto_falls_back_to_tfidf_when_onnx_runtime_cannot_load(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.delenv("HIVE_READER_URL", raising=False)
    monkeypatch.delenv("HIVE_READER_API_KEY_FILE", raising=False)
    monkeypatch.setattr(local_ml, "local_ml_available", lambda: True)

    def broken_runtime(self: Any) -> None:
        raise ImportError("libonnxruntime.so: cannot open shared object file")

    monkeypatch.setattr(local_ml.BgeSmallOnnxEmbedder, "_ensure_loaded", broken_runtime)
    store = JobStore(tmp_path / "jobs")
    root = tmp_path / "corpus"
    _build_over_cap_corpus(root)
    jobs = ["--jobs-dir", str(store.directory)]

    assert main([*jobs, "plan-splits", str(root), "--scope", "widgets"]) == 0
    auto_out = json.loads(capsys.readouterr().out)
    assert auto_out["embedder"].startswith("tfidf (fell back from local-ml:")
    assert auto_out["plans"][0]["method"] == "tfidf_ward"
