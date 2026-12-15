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
from hive_reader.embed import MAX_BATCH_TEXTS, l2_normalize
from hive_reader.gpu import Arbiter, GpuBusy
from hive_reader.models import EMBED, VERIFY
from hive_reader.verify import MAX_BATCH_PAIRS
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


class FakeEmbed:
    model_id = EMBED.version

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.seen: list[list[str]] = []

    async def embed(self, texts: list[str]) -> dict:
        if self.error:
            raise self.error
        self.seen.append(list(texts))
        rows = [l2_normalize([float(len(t) + 1), 1.0, 0.5]) for t in texts]
        return {"model": self.model_id, "dim": 3, "embeddings": rows}


class FakeVerify:
    model_id = VERIFY.version

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.seen: list[list[tuple[str, str]]] = []

    async def verify(self, pairs: list[tuple[str, str]]) -> dict:
        if self.error:
            raise self.error
        self.seen.append(list(pairs))
        scores = [
            {"entailment": 0.9, "neutral": 0.07, "contradiction": 0.03}
            for _ in pairs
        ]
        return {"model": self.model_id, "scores": scores}


def png(size: tuple[int, int] = (40, 20), mode: str = "RGB") -> bytes:
    buffer = io.BytesIO()
    Image.new(mode, size, (0, 0, 0, 0) if mode == "RGBA" else (10, 20, 30)).save(
        buffer, format="PNG")
    return buffer.getvalue()


def client(
    docling: httpx.MockTransport,
    api_key: str | None = None,
    reader: Reader | None = None,
    *,
    embed: FakeEmbed | None = ...,  # type: ignore[assignment]
    verify: FakeVerify | None = ...,  # type: ignore[assignment]
) -> TestClient:
    embed_svc = FakeEmbed() if embed is ... else embed
    verify_svc = FakeVerify() if verify is ... else verify
    services = Services(
        arbiter=Arbiter(
            [StandIn("clip"), StandIn("embed"), StandIn("verify")],
            {},
            idle_s=15,
            wait_s=0,
            free_mib=lambda: 12000,
        ),
        clip=Clip(),
        reader=reader or Reader(),  # type: ignore[arg-type]
        docling=DoclingProxy("http://docling:5001", transport=docling),
        device="cuda:0 Test GPU",
        api_key=api_key,
        max_upload_bytes=1000,
        embed=embed_svc,
        verify=verify_svc,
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
    assert body["features"] == {
        "docling": True,
        "clip": True,
        "paddleocr_vl": True,
        "embed": True,
        "verify": True,
    }
    assert body["versions"]["docling"] == "2.155.0"
    assert body["versions"]["clip"].startswith(
        "openai/clip-vit-large-patch14-336@ce19dc912ca5cd21c8a653c79e251e808ccabcd1 prompts=")
    assert body["versions"]["paddleocr_vl"] == (
        "PaddlePaddle/PaddleOCR-VL-1.6@7eb299a0d1cc8368566523e2f75a2aea95033bb5")
    assert body["versions"]["layout"] == (
        "PaddlePaddle/PP-DocLayoutV3_safetensors@e4f489dc536556fc1be02b973ba06756e0d4a2ac")
    assert body["versions"]["embed"] == EMBED.version
    assert body["versions"]["verify"] == VERIFY.version
    assert body["endpoints"]["embed"] == "/v1/text/embed"
    assert body["endpoints"]["verify"] == "/v1/text/verify"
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


def test_text_embed_contract_auth_and_validation():
    embed = FakeEmbed()
    with client(docling_serve([]), api_key="s3cret", embed=embed) as api:
        assert api.post("/v1/text/embed", json={"texts": ["alpha"]}).status_code == 401
        assert embed.seen == []
        headers = {"X-Api-Key": "s3cret"}
        resp = api.post("/v1/text/embed", json={"texts": ["alpha", "beta text"]}, headers=headers)
        assert resp.status_code == 200
        # The route hands the texts to the service unchanged and returns its payload as is.
        assert embed.seen == [["alpha", "beta text"]]
        assert resp.json() == {
            "model": EMBED.version,
            "dim": 3,
            "embeddings": [
                pytest.approx([6.0 / 37.25**0.5, 1.0 / 37.25**0.5, 0.5 / 37.25**0.5]),
                pytest.approx([10.0 / 101.25**0.5, 1.0 / 101.25**0.5, 0.5 / 101.25**0.5]),
            ],
        }

        assert api.post("/v1/text/embed", json={"texts": []}, headers=headers).status_code == 422
        too_many = ["x"] * (MAX_BATCH_TEXTS + 1)
        resp_many = api.post("/v1/text/embed", json={"texts": too_many}, headers=headers)
        assert resp_many.status_code == 422
        too_long = ["x" * 33_000]
        resp_long = api.post("/v1/text/embed", json={"texts": too_long}, headers=headers)
        assert resp_long.status_code == 422


def test_text_verify_contract_auth_and_validation():
    verify = FakeVerify()
    with client(docling_serve([]), api_key="s3cret", verify=verify) as api:
        pair = {
            "premise": "Default timeout is 30 seconds.",
            "hypothesis": "Timeout defaults to 30s.",
        }
        assert api.post("/v1/text/verify", json={"pairs": [pair]}).status_code == 401
        assert verify.seen == []
        headers = {"X-Api-Key": "s3cret"}
        resp = api.post("/v1/text/verify", json={"pairs": [pair]}, headers=headers)
        assert resp.status_code == 200
        # The route hands the pairs to the service unchanged and returns its payload as is.
        assert verify.seen == [[(pair["premise"], pair["hypothesis"])]]
        assert resp.json() == {
            "model": VERIFY.version,
            "scores": [{"entailment": 0.9, "neutral": 0.07, "contradiction": 0.03}],
        }

        assert api.post("/v1/text/verify", json={"pairs": []}, headers=headers).status_code == 422
        too_many = [pair] * (MAX_BATCH_PAIRS + 1)
        resp_many = api.post("/v1/text/verify", json={"pairs": too_many}, headers=headers)
        assert resp_many.status_code == 422
        too_long = [{"premise": "x" * 33_000, "hypothesis": "ok"}]
        resp_long = api.post("/v1/text/verify", json={"pairs": too_long}, headers=headers)
        assert resp_long.status_code == 422


def test_text_endpoints_answer_503_when_unconfigured_or_gpu_busy():
    with client(docling_serve([]), embed=None, verify=None) as api:
        caps = api.get("/capabilities").json()
        assert caps["features"]["embed"] is False
        assert caps["features"]["verify"] is False
        assert caps["versions"]["embed"] is None
        assert caps["versions"]["verify"] is None
        assert "embed" not in caps["endpoints"]
        assert "verify" not in caps["endpoints"]
        assert api.post("/v1/text/embed", json={"texts": ["hello"]}).status_code == 503
        assert api.post(
            "/v1/text/verify",
            json={"pairs": [{"premise": "a", "hypothesis": "b"}]},
        ).status_code == 503

    with client(
        docling_serve([]),
        embed=FakeEmbed(GpuBusy("embed needs 500 MiB")),
        verify=FakeVerify(GpuBusy("verify needs 850 MiB")),
    ) as api:
        r1 = api.post("/v1/text/embed", json={"texts": ["hello"]})
        r2 = api.post("/v1/text/verify", json={"pairs": [{"premise": "a", "hypothesis": "b"}]})
        assert r1.status_code == 503 and r1.headers.get("Retry-After") == "30"
        assert r2.status_code == 503 and r2.headers.get("Retry-After") == "30"
