"""The v1 HTTP contract with the models and docling-serve stood in for: response shapes,
docling-serve pass-through, optional X-Api-Key auth, and the errors a caller gets when
the card is busy or the upload is not a picture."""

from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from hive_reader.app import Services, create_app
from hive_reader.docling import DoclingProxy
from hive_reader.gpu import Arbiter, GpuBusy
from hive_reader.vlm import VlmUnavailable

FIXTURES = Path(__file__).parent / "fixtures"
# docling-serve's own /version answer, read from the deployed 1.41.0.
DOCLING_VERSION = json.loads((FIXTURES / "docling-version.json").read_text())


class StandIn:
    def __init__(self, name: str) -> None:
        self.name = name
        self.need_mib = 0
        self.loaded = False

    async def load(self) -> None:
        self.loaded = True

    async def unload(self) -> None:
        self.loaded = False


class Clip:
    async def classify(self, image: Image.Image) -> dict:
        return {"size": list(image.size), "corner": list(image.getpixel((0, 0)))}


class Reader:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error

    async def table(self, image: Image.Image) -> dict:
        if self.error:
            raise self.error
        return {"table_of": list(image.size)}


def png(size: tuple[int, int] = (40, 20), mode: str = "RGB") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size, (0, 0, 0, 0) if mode == "RGBA" else (10, 20, 30)).save(
        buffer, format="PNG")
    return buffer.getvalue()


def client(docling: httpx.MockTransport, api_key: str | None = None,
           reader: Reader | None = None) -> TestClient:
    services = Services(
        arbiter=Arbiter([StandIn("clip")], {}, idle_s=15, wait_s=0, free_mib=lambda: 12000),
        clip=Clip(),
        reader=reader or Reader(),  # type: ignore[arg-type]
        docling=DoclingProxy("http://docling:5001", transport=docling),
        device="cuda:0 Test GPU",
        api_key=api_key,
        max_upload_bytes=1000,
    )
    return TestClient(create_app(services))


def docling_serve(seen: list[httpx.Request]) -> httpx.MockTransport:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/version":
            return httpx.Response(200, json=DOCLING_VERSION)
        if request.url.path == "/v1/convert/file":
            return httpx.Response(200, json={"status": "success", "document": {
                "json_content": {"schema_name": "DoclingDocument"}}})
        return httpx.Response(404)

    return httpx.MockTransport(handle)


def test_capabilities_names_every_feature_and_pinned_version():
    with client(docling_serve([])) as api:
        body = api.get("/capabilities").json()
    assert body["api_version"] == "1"
    assert body["features"] == {"docling": True, "clip": True, "paddleocr_vl": True}
    assert body["versions"]["docling"] == "2.155.0"
    assert body["versions"]["clip"].startswith(
        "openai/clip-vit-large-patch14-336@ce19dc912ca5cd21c8a653c79e251e808ccabcd1 prompts=")
    assert body["versions"]["paddleocr_vl"] == (
        "PaddlePaddle/PaddleOCR-VL-1.6@7eb299a0d1cc8368566523e2f75a2aea95033bb5")
    assert body["versions"]["layout"] == (
        "PaddlePaddle/PP-DocLayoutV3_safetensors@e4f489dc536556fc1be02b973ba06756e0d4a2ac")
    assert body["device"] == "cuda:0 Test GPU"


def test_capabilities_reports_docling_off_when_docling_serve_does_not_answer():
    down = httpx.MockTransport(lambda request: httpx.Response(502))
    with client(down) as api:
        body = api.get("/capabilities").json()
    assert body["features"]["docling"] is False
    assert body["versions"]["docling"] is None


def test_read_file_passes_the_document_and_options_to_docling_serve():
    seen: list[httpx.Request] = []
    with client(docling_serve(seen)) as api:
        # The reader client's field is file; docling-serve's is files.
        answer = api.post("/v1/read/file", files={"file": ("source.pdf", b"%PDF-1.7 body")},
                          data={"do_ocr": "false", "to_formats": ["json", "md"]})
    assert answer.status_code == 200
    assert answer.json()["document"]["json_content"]["schema_name"] == "DoclingDocument"
    sent = seen[-1]
    assert sent.url.path == "/v1/convert/file"
    body = sent.read()
    assert b'name="files"; filename="source.pdf"' in body and b"%PDF-1.7 body" in body
    assert body.count(b'name="to_formats"') == 2 and b'name="do_ocr"' in body


def test_read_file_asks_docling_serve_for_the_docling_document_by_default():
    seen: list[httpx.Request] = []
    with client(docling_serve(seen)) as api:
        api.post("/v1/read/file", files={"files": ("source.docx", b"PK body")})
    body = seen[-1].read()
    assert b'name="to_formats"\r\n\r\njson\r\n' in body


def test_an_api_key_file_makes_every_route_but_health_require_it():
    with client(docling_serve([]), api_key="s3cret") as api:
        assert api.get("/health").status_code == 200
        assert api.get("/capabilities").status_code == 401
        assert api.get("/capabilities", headers={"X-Api-Key": "wrong"}).status_code == 401
        assert api.post("/v1/picture/classify", files={"file": ("p.png", png())}
                        ).status_code == 401
        assert api.get("/capabilities", headers={"X-Api-Key": "s3cret"}).status_code == 200


def test_a_transparent_picture_is_read_on_white():
    with client(docling_serve([])) as api:
        body = api.post("/v1/picture/classify",
                        files={"file": ("p.png", png(mode="RGBA"))}).json()
    assert body == {"size": [40, 20], "corner": [255, 255, 255]}


@pytest.mark.parametrize(
    ("upload", "status"),
    [(b"not a picture", 422), (png((400, 400)) + b"\0" * 1000, 413)],
)
def test_a_bad_or_oversized_upload_is_refused(upload: bytes, status: int):
    with client(docling_serve([])) as api:
        answer = api.post("/v1/picture/classify", files={"file": ("p.png", upload)})
    assert answer.status_code == status


@pytest.mark.parametrize(
    ("error", "retry_after"),
    [
        # The card stays busy past the wait: the caller may try again later.
        (GpuBusy("paddleocr_vl needs 3200 MiB of GPU memory free"), "30"),
        # vLLM did not start or answer: a retry has no known time to succeed.
        (VlmUnavailable("vLLM exited during start with 1"), None),
    ],
)
def test_a_model_that_cannot_run_answers_503(error: Exception, retry_after: str | None):
    with client(docling_serve([]), reader=Reader(error)) as api:
        answer = api.post("/v1/picture/table", files={"file": ("p.png", png())})
    assert answer.status_code == 503
    assert answer.headers.get("Retry-After") == retry_after
