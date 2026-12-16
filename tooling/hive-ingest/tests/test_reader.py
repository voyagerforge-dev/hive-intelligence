"""Unit and contract tests for the unified `ReaderClient`, RGB normalization, CLI options, and
MCP security boundaries. Uses `httpx.MockTransport` and synthetic data only (no live network)."""
from __future__ import annotations

import io
import json
from email.parser import BytesParser
from email.policy import default

import httpx
import pytest
from PIL import Image

from hiveingest import images
from hiveingest.cli import main
from hiveingest.docling import (
    ConversionError,
    DoclingReader,
    LocalDocling,
)
from hiveingest.jobs import JobStore
from hiveingest.reader import (
    TEXT_CHARS_LIMIT,
    Capabilities,
    FeatureUnavailableError,
    ReaderClient,
)
from hiveingest.server import build_server
from tests.doclingjson import Doc
from tests.fake_docling import FakeServe, fake_local, serving


def _doc(text: str = "hello") -> dict:
    doc = Doc()
    doc.text(text)
    return doc.json()


def _multipart_file(request: httpx.Request) -> tuple[str, str, bytes, dict[str, str]]:
    """Extract `(field_name, filename, file_bytes, form_fields)` from an httpx multipart POST."""
    header = f"Content-Type: {request.headers['content-type']}\r\n\r\n".encode()
    msg = BytesParser(policy=default).parsebytes(header + request.content)
    field_name = filename = ""
    file_bytes = b""
    fields: dict[str, str] = {}
    for part in msg.iter_parts():
        name = str(part.get_param("name", header="content-disposition") or "")
        part_filename = part.get_filename()
        if part_filename is not None:
            field_name = name
            filename = part_filename
            file_bytes = part.get_payload(decode=True)
        else:
            fields[name] = part.get_content().strip()
    return field_name, filename, file_bytes, fields


def _caps_body(
    *,
    docling: bool = True,
    clip: bool = True,
    paddleocr_vl: bool = True,
    embed: bool | None = None,
    verify: bool | None = None,
    docling_version: str = "2.156.0",
    api_version: str = "1",
) -> dict:
    features: dict[str, bool] = {
        "docling": docling,
        "clip": clip,
        "paddleocr_vl": paddleocr_vl,
    }
    versions: dict[str, str] = {
        "docling": docling_version,
        "clip": "openclip-vit-b-32-v1",
        "paddleocr_vl": "paddleocr-vl-0.9b",
        "layout": "pp-doclayout-l-v1",
    }
    if embed is not None:
        features["embed"] = embed
        if embed:
            versions["embed"] = "BAAI/bge-small-en-v1.5@test"
    if verify is not None:
        features["verify"] = verify
        if verify:
            versions["verify"] = "MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli@test"
    return {
        "api_version": api_version,
        "features": features,
        "versions": versions,
        "device": "cuda:0",
    }


def _rgba_png(color=(10, 20, 30, 0), size=(40, 20)) -> bytes:
    out = io.BytesIO()
    Image.new("RGBA", size, color).save(out, format="PNG")
    return out.getvalue()


def _transparent_gif(size=(40, 20)) -> bytes:
    out = io.BytesIO()
    img = Image.new("P", size, 0)
    img.putpalette([0, 0, 0, 200, 10, 10] + [0] * (254 * 3))
    img.save(out, format="GIF", transparency=0)
    return out.getvalue()


# -- capabilities & legacy fallback ---------------------------------------------------------------

def test_capabilities_v1_and_unified_read_file():
    seen: list[tuple[str, str, str | None]] = []
    uploaded: list[tuple[str, str, bytes, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.headers.get("X-Api-Key")))
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body())
        if request.url.path == "/v1/read/file":
            uploaded.append(_multipart_file(request))
            return httpx.Response(200, json={
                "status": "success",
                "document": _doc("from unified"),
                "errors": [],
            })
        return httpx.Response(404)

    client = ReaderClient(
        "http://user:secret-pass@reader.invalid:8080",
        api_key="reader-key-1",
        transport=httpx.MockTransport(handler),
    )
    caps = client.capabilities()
    assert caps == Capabilities(
        api_version="1",
        unified=True,
        docling=True,
        clip=True,
        paddleocr_vl=True,
        versions={
            "docling": "2.156.0",
            "clip": "openclip-vit-b-32-v1",
            "paddleocr_vl": "paddleocr-vl-0.9b",
            "layout": "pp-doclayout-l-v1",
        },
        device="cuda:0",
    )
    reader = DoclingReader(client, LocalDocling(version=lambda: None))
    assert reader.is_unified() is True
    assert reader.has_feature("clip") is True
    assert reader.has_feature("paddleocr_vl") is True

    result = reader.convert(b"PK-bytes", "docx")
    assert result.document == _doc("from unified")
    assert result.status == "success"
    assert result.converter == {
        "via": "reader",
        "url": "http://reader.invalid:8080",
        "api_version": "1",
        "endpoint": "/v1/read/file",
        "clip": "openclip-vit-b-32-v1",
        "docling": "2.156.0",
        "layout": "pp-doclayout-l-v1",
        "paddleocr_vl": "paddleocr-vl-0.9b",
        "device": "cuda:0",
    }
    assert "secret-pass" not in json.dumps(result.converter)
    assert all(key == "reader-key-1" for _, _, key in seen)
    (field_name, filename, data, fields) = uploaded[0]
    assert (field_name, filename, data) == ("file", "source.docx", b"PK-bytes")
    assert fields["to_formats"] == "json"
    assert fields["do_picture_classification"] == "true"


def test_capabilities_404_falls_back_to_legacy_docling_serve():
    with serving(FakeServe(_doc("from legacy"), pending_polls=0)) as fake:
        client = ReaderClient(fake.url, api_key="legacy-key")
        caps = client.capabilities()
        assert caps == Capabilities(
            api_version="legacy",
            unified=False,
            docling=True,
            clip=False,
            paddleocr_vl=False,
            versions={"docling": "2.156.0"},
            device="",
        )
        reader = DoclingReader(client, LocalDocling(version=lambda: None))
        assert reader.is_unified() is False
        assert reader.has_feature("clip") is False
        assert reader.has_feature("paddleocr_vl") is False
        result = reader.convert(b"PK-bytes", "docx")
    assert result.document == _doc("from legacy")
    assert result.converter == {"via": "docling-serve", "url": fake.url, "docling": "2.156.0"}
    assert set(fake.keys) == {"legacy-key"}


def test_unified_reader_refuses_old_docling_or_wrong_api_version_before_upload():
    uploads = 0

    def old_docling(request: httpx.Request) -> httpx.Response:
        nonlocal uploads
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body(docling_version="2.100.0"))
        uploads += 1
        return httpx.Response(200)

    client = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(old_docling))
    with pytest.raises(ConversionError, match=r"2\.100\.0, older than 2\.155\.0"):
        client.capabilities()
    assert uploads == 0

    def bad_version(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_caps_body(api_version="2"))

    client2 = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(bad_version))
    with pytest.raises(ConversionError, match="api_version '2'"):
        client2.capabilities()


def test_unified_reader_falls_back_to_local_docling_when_docling_feature_disabled(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body(docling=False, clip=True))
        return httpx.Response(404)

    cmd, _ = fake_local(tmp_path / "local", _doc("local fallback"))
    client = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(handler))
    reader = DoclingReader(client, LocalDocling(command=cmd, version=lambda: "2.156.0"))
    result = reader.convert(b"PK", "docx")
    assert result.document == _doc("local fallback")
    assert result.converter["via"] == "local"
    assert "docling feature is disabled" in result.converter["fallback_reason"]


# -- picture endpoints & RGB normalization --------------------------------------------------------

def test_picture_endpoints_normalize_transparent_png_and_gif_to_white_rgb():
    received_images: list[tuple[str, str, Image.Image]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body())
        field_name, filename, raw, _ = _multipart_file(request)
        assert field_name == "file" and filename == "source.png"
        with Image.open(io.BytesIO(raw)) as img:
            received_images.append((request.url.path, img.mode, img.copy()))
        if request.url.path == "/v1/picture/classify":
            return httpx.Response(200, json={
                "label": "content",
                "probabilities": {"content": 0.96, "decoration": 0.04},
                "kind_hint": "table",
                "model": "openclip-vit-b-32-v1",
            })
        if request.url.path == "/v1/picture/table":
            return httpx.Response(200, json={
                "tables": [{
                    "num_rows": 2,
                    "num_cols": 2,
                    "cells": [
                        {"row": 0, "col": 0, "text": "Key"},
                        {"row": 0, "col": 1, "text": "Value"},
                        {"row": 1, "col": 0, "text": "A"},
                        {"row": 1, "col": 1, "text": "1"},
                    ],
                }],
                "layout_regions": [{"label": "table", "text": "Summary"}],
                "finish_reason": "stop",
                "model": "paddleocr-vl-0.9b",
            })
        if request.url.path == "/v1/picture/positions":
            return httpx.Response(200, json={
                "layout_regions": [{"label": "text", "text": "Planner"}],
                "spans": [{"text": "Planner", "polygon": [[0, 0], [20, 0], [20, 10], [0, 10]]}],
                "finish_reason": "stop",
                "model": "paddleocr-vl-0.9b",
            })
        return httpx.Response(404)

    client = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(handler))
    cls = client.classify_picture(_rgba_png())
    assert (cls.label, cls.kind_hint, cls.model) == ("content", "table", "openclip-vit-b-32-v1")
    assert cls.probabilities == {"content": 0.96, "decoration": 0.04}
    assert cls.converter["endpoint"] == "/v1/picture/classify"

    tbl = client.read_picture_table(_transparent_gif())
    assert tbl.finish_reason == "stop" and len(tbl.tables) == 1
    assert tbl.converter["endpoint"] == "/v1/picture/table"

    pos = client.read_picture_positions(_rgba_png())
    assert pos.finish_reason == "stop" and pos.spans[0]["text"] == "Planner"
    assert pos.converter["endpoint"] == "/v1/picture/positions"

    # Every uploaded picture was normalized to opaque RGB with white background.
    assert len(received_images) == 3
    for _, mode, img in received_images:
        assert mode == "RGB"
        assert img.getpixel((0, 0)) == (255, 255, 255)


def test_picture_api_rejects_invalid_bytes_before_sending():
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body())
        called = True
        return httpx.Response(200)

    client = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(handler))
    with pytest.raises(ConversionError, match="cannot be normalized to RGB PNG"):
        client.classify_picture(b"not-a-picture")
    assert called is False


def test_picture_api_rejects_disabled_features_and_invalid_finish_reason():
    def disabled(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_caps_body(clip=False, paddleocr_vl=False))

    client = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(disabled))
    with pytest.raises(ConversionError, match="feature 'clip' is not available"):
        client.classify_picture(_rgba_png())
    with pytest.raises(ConversionError, match="feature 'paddleocr_vl' is not available"):
        client.read_picture_table(_rgba_png())

    def bad_finish(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body())
        return httpx.Response(200, json={
            "tables": [], "layout_regions": [], "finish_reason": "unknown", "model": "m",
        })

    client2 = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(bad_finish))
    with pytest.raises(ConversionError, match="invalid finish_reason"):
        client2.read_picture_table(_rgba_png())


def test_redirects_are_never_followed():
    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "http://other.invalid/capabilities"})

    client = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(redirect))
    with pytest.raises(ConversionError, match="HTTP 302"):
        client.capabilities()


def test_images_for_picture_api_composites_semi_transparent_pixels():
    raw = _rgba_png(color=(0, 0, 0, 0), size=(8, 8))
    out, fmt = images.for_picture_api(raw)
    assert fmt == "png"
    with Image.open(io.BytesIO(out)) as img:
        assert img.mode == "RGB"
        assert img.getpixel((0, 0)) == (255, 255, 255)


# -- CLI & MCP security boundaries ---------------------------------------------------------------

@pytest.mark.parametrize(("options", "expected"), [
    (["--reader-url", "reader.invalid"], "--reader-url"),
    (["--reader-api-key-file", "/no/such/reader-key"], "--reader-api-key-file"),
    (["--reader-url", "http://a.invalid", "--docling-url", "http://b.invalid"], "not both"),
    (
        ["--reader-api-key-file", "/a", "--docling-api-key-file", "/b"],
        "not both",
    ),
])
def test_cli_reader_option_validation(tmp_path, capsys, options, expected):
    rc = main([
        "--jobs-dir", str(tmp_path), *options, "extract", "20300101T000000Z-00000000",
    ])
    assert rc == 1
    assert expected in capsys.readouterr().err


def test_mcp_tools_never_expose_reader_url_or_api_key_parameters(tmp_path):
    store = JobStore(tmp_path / "jobs")
    reader = DoclingReader(None, LocalDocling(version=lambda: None))
    mcp = build_server(store, reader)
    for tool in mcp._tool_manager.list_tools():
        props = set((tool.parameters or {}).get("properties", {}))
        assert "reader_url" not in props
        assert "docling_url" not in props
        assert "reader_api_key_file" not in props
        assert "docling_api_key_file" not in props


# -- v1.1 text ML endpoints (embed + verify) ------------------------------------------------------


def test_reader_embed_texts_and_verify_pairs_batch_and_authenticate():
    embed_batches: list[int] = []
    verify_batches: list[int] = []
    seen_keys: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_keys.append(request.headers.get("X-Api-Key"))
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body(embed=True, verify=True))
        if request.url.path == "/v1/text/embed":
            payload = json.loads(request.content)
            texts = payload["texts"]
            embed_batches.append(len(texts))
            return httpx.Response(
                200,
                json={
                    "model": "BAAI/bge-small-en-v1.5@test",
                    "dim": 2,
                    "embeddings": [[0.6, 0.8] for _ in texts],
                },
            )
        if request.url.path == "/v1/text/verify":
            payload = json.loads(request.content)
            pairs = payload["pairs"]
            verify_batches.append(len(pairs))
            return httpx.Response(
                200,
                json={
                    "model": "MoritzLaurer/DeBERTa-v3-base-mnli-fever-anli@test",
                    "scores": [
                        {"entailment": 0.91, "neutral": 0.06, "contradiction": 0.03}
                        for _ in pairs
                    ],
                },
            )
        return httpx.Response(404)

    client = ReaderClient(
        "http://reader.invalid",
        api_key="ml-secret",
        transport=httpx.MockTransport(handler),
    )
    caps = client.capabilities()
    assert caps.embed is True and caps.verify is True
    assert client.embed_texts([]) == []
    assert client.verify_pairs([]) == []

    # Exceed single-request batch limits to verify automatic chunking.
    vectors = client.embed_texts([f"doc {i}" for i in range(260)])
    assert len(vectors) == 260
    assert embed_batches == [256, 4]
    assert vectors[0] == [0.6, 0.8]

    scores = client.verify_pairs([(f"p{i}", f"h{i}") for i in range(130)])
    assert len(scores) == 130
    assert verify_batches == [128, 2]
    assert scores[0].entailment == 0.91
    assert scores[0].neutral == 0.06
    assert scores[0].contradiction == 0.03
    assert scores[0].not_entailment == pytest.approx(0.09)
    assert set(seen_keys) == {"ml-secret"}


def test_reader_text_batches_stay_within_the_server_total_character_limit():
    server_total_limit = 512_000  # hive-reader rejects a request above this with HTTP 422.
    embed_sent: list[list[str]] = []
    verify_sent: list[list[list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body(embed=True, verify=True))
        if request.url.path == "/v1/text/embed":
            texts = json.loads(request.content)["texts"]
            embed_sent.append(texts)
            if sum(len(t) for t in texts) > server_total_limit:
                return httpx.Response(422, json={"detail": "total text length too large"})
            return httpx.Response(
                200, json={"model": "m", "dim": 2, "embeddings": [[0.6, 0.8] for _ in texts]}
            )
        pairs = json.loads(request.content)["pairs"]
        verify_sent.append([[p["premise"], p["hypothesis"]] for p in pairs])
        if sum(len(p["premise"]) + len(p["hypothesis"]) for p in pairs) > server_total_limit:
            return httpx.Response(422, json={"detail": "total pair length too large"})
        return httpx.Response(
            200,
            json={
                "model": "m",
                "scores": [
                    {"entailment": 0.9, "neutral": 0.07, "contradiction": 0.03} for _ in pairs
                ],
            },
        )

    client = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(handler))

    texts = [f"{i:04d}" + "x" * 2_396 for i in range(240)]
    assert len(client.embed_texts(texts)) == 240
    assert [t for batch in embed_sent for t in batch] == texts
    assert len(embed_sent) > 1
    assert all(sum(len(t) for t in batch) <= server_total_limit for batch in embed_sent)

    pairs = [("p" * 2_000 + f"{i:04d}", "h" * 3_000) for i in range(120)]
    assert len(client.verify_pairs(pairs)) == 120
    assert [tuple(pair) for batch in verify_sent for pair in batch] == pairs
    assert len(verify_sent) > 1
    assert all(
        sum(len(a) + len(b) for a, b in batch) <= server_total_limit for batch in verify_sent
    )


def test_reader_text_endpoints_handle_v1_0_missing_feature_and_404_gracefully():
    def v1_0_caps(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body())
        return httpx.Response(404)

    v1_0 = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(v1_0_caps))
    assert v1_0.capabilities().embed is False
    assert v1_0.capabilities().verify is False
    with pytest.raises(FeatureUnavailableError, match="feature 'embed' is not available"):
        v1_0.embed_texts(["alpha"])
    with pytest.raises(FeatureUnavailableError, match="feature 'verify' is not available"):
        v1_0.verify_pairs([("p", "h")])

    # Even if capabilities advertised embed/verify, an HTTP 404 surfaces FeatureUnavailableError.
    def missing_routes(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body(embed=True, verify=True))
        return httpx.Response(404, text="Not Found")

    partial = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(missing_routes))
    with pytest.raises(FeatureUnavailableError, match="HTTP 404"):
        partial.embed_texts(["alpha"])
    with pytest.raises(FeatureUnavailableError, match="HTTP 404"):
        partial.verify_pairs([("p", "h")])


def test_reader_text_endpoints_reject_malformed_payloads():
    def bad_embed(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body(embed=True, verify=True))
        if request.url.path == "/v1/text/embed":
            return httpx.Response(200, json={"model": "m", "dim": 2, "embeddings": [[1.0, 2.0, 3.0]]})
        return httpx.Response(
            200,
            json={"model": "m", "scores": [{"entailment": 1.5, "neutral": 0.0, "contradiction": 0.0}]},
        )

    client = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(bad_embed))
    with pytest.raises(ConversionError, match="disagrees with vector length"):
        client.embed_texts(["alpha"])
    with pytest.raises(ConversionError, match="invalid 'entailment'"):
        client.verify_pairs([("p", "h")])


def test_reader_text_endpoints_truncate_oversized_inputs_before_posting():
    server_char_cap = 32_000
    verify_sent: list[dict[str, str]] = []
    embed_sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/capabilities":
            return httpx.Response(200, json=_caps_body(embed=True, verify=True))
        if request.url.path == "/v1/text/verify":
            pairs = json.loads(request.content)["pairs"]
            for pair in pairs:
                if len(pair["premise"]) >= server_char_cap or len(pair["hypothesis"]) >= server_char_cap:
                    return httpx.Response(422, json={"detail": "text length at or over cap"})
            verify_sent.extend(pairs)
            scores = []
            for pair in pairs:
                if pair["hypothesis"] == "exact short hypothesis":
                    scores.append({"entailment": 0.88, "neutral": 0.08, "contradiction": 0.04})
                else:
                    scores.append({"entailment": 0.91, "neutral": 0.06, "contradiction": 0.03})
            return httpx.Response(200, json={"model": "m", "scores": scores})
        if request.url.path == "/v1/text/embed":
            texts = json.loads(request.content)["texts"]
            for text in texts:
                if len(text) >= server_char_cap:
                    return httpx.Response(422, json={"detail": "text length at or over cap"})
            embed_sent.extend(texts)
            embeddings = [
                [0.1, 0.9] if text == "short embed text" else [0.6, 0.8]
                for text in texts
            ]
            return httpx.Response(200, json={"model": "m", "dim": 2, "embeddings": embeddings})
        return httpx.Response(404)

    client = ReaderClient("http://reader.invalid", transport=httpx.MockTransport(handler))

    long_premise = "PREMISE_PREFIX:" + ("p" * 40_000) + ":PREMISE_SUFFIX"
    exact_cap_hypothesis = "HYP_PREFIX:" + ("h" * (server_char_cap - len("HYP_PREFIX:")))
    short_pair = ("exact short premise", "exact short hypothesis")

    scores = client.verify_pairs([
        (long_premise, "normal hypothesis"),
        ("normal premise", exact_cap_hypothesis),
        short_pair,
    ])
    assert len(scores) == 3
    assert scores[0].entailment == 0.91
    assert scores[1].entailment == 0.91
    assert scores[2].entailment == 0.88
    assert len(verify_sent) == 3
    assert all(
        len(p["premise"]) < server_char_cap and len(p["hypothesis"]) < server_char_cap
        for p in verify_sent
    )
    assert verify_sent[0]["premise"] == long_premise[:TEXT_CHARS_LIMIT]
    assert verify_sent[0]["hypothesis"] == "normal hypothesis"
    assert verify_sent[1]["premise"] == "normal premise"
    assert verify_sent[1]["hypothesis"] == exact_cap_hypothesis[:TEXT_CHARS_LIMIT]
    assert (verify_sent[2]["premise"], verify_sent[2]["hypothesis"]) == short_pair

    long_embed = "EMBED_PREFIX:" + ("e" * 45_000) + ":EMBED_SUFFIX"
    exact_cap_embed = "x" * server_char_cap
    vectors = client.embed_texts([long_embed, exact_cap_embed, "short embed text"])
    assert len(vectors) == 3
    assert vectors[0] == [0.6, 0.8]
    assert vectors[1] == [0.6, 0.8]
    assert vectors[2] == [0.1, 0.9]
    assert len(embed_sent) == 3
    assert all(len(t) < server_char_cap for t in embed_sent)
    assert embed_sent[0] == long_embed[:TEXT_CHARS_LIMIT]
    assert embed_sent[1] == exact_cap_embed[:TEXT_CHARS_LIMIT]
    assert embed_sent[2] == "short embed text"
