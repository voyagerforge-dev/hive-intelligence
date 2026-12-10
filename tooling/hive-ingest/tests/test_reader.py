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
from hiveingest.reader import Capabilities, ReaderClient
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
    docling_version: str = "2.156.0",
    api_version: str = "1",
) -> dict:
    return {
        "api_version": api_version,
        "features": {
            "docling": docling,
            "clip": clip,
            "paddleocr_vl": paddleocr_vl,
        },
        "versions": {
            "docling": docling_version,
            "clip": "openclip-vit-b-32-v1",
            "paddleocr_vl": "paddleocr-vl-0.9b",
            "layout": "pp-doclayout-l-v1",
        },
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
        if request.url.path == "/v1/picture/read":
            return httpx.Response(200, json={
                "tables": [],
                "spans": [{"text": "Broker", "polygon": [[1, 2], [11, 2], [11, 12], [1, 12]]}],
                "layout_regions": [],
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

    composite = client.read_picture(_transparent_gif())
    assert composite.finish_reason == "stop" and composite.spans[0]["text"] == "Broker"
    assert composite.converter["endpoint"] == "/v1/picture/read"

    # Every uploaded picture was normalized to opaque RGB with white background.
    assert len(received_images) == 4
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
