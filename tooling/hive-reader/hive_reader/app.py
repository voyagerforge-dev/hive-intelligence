"""The v1 HTTP API."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass, field
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, field_validator
from starlette.datastructures import UploadFile as StarletteUpload

from . import API_VERSION
from .clip import MODEL as CLIP_MODEL
from .docling import DoclingProxy
from .embed import MAX_BATCH_TEXTS
from .embed import MAX_TEXT_CHARS as EMBED_MAX_TEXT_CHARS
from .embed import MAX_TOTAL_CHARS as EMBED_MAX_TOTAL_CHARS
from .gpu import Arbiter, GpuBusy
from .images import BadPicture, decode
from .models import EMBED, LAYOUT, PADDLEOCR_VL, VERIFY
from .pipeline import Reader
from .verify import MAX_BATCH_PAIRS
from .verify import MAX_TEXT_CHARS as VERIFY_MAX_TEXT_CHARS
from .verify import MAX_TOTAL_CHARS as VERIFY_MAX_TOTAL_CHARS
from .vlm import VlmUnavailable

log = logging.getLogger("hive_reader")

Picture = Annotated[UploadFile, File(description="the picture, any format Pillow reads")]


class EmbedRequest(BaseModel):
    texts: list[str]

    @field_validator("texts")
    @classmethod
    def _validate_texts(cls, texts: list[str]) -> list[str]:
        if not texts:
            raise ValueError("texts must be a non-empty list")
        if len(texts) > MAX_BATCH_TEXTS:
            raise ValueError(f"texts batch exceeds maximum of {MAX_BATCH_TEXTS} items")
        total_chars = 0
        for idx, text in enumerate(texts):
            if len(text) > EMBED_MAX_TEXT_CHARS:
                raise ValueError(
                    f"texts[{idx}] exceeds maximum length of {EMBED_MAX_TEXT_CHARS} characters"
                )
            total_chars += len(text)
        if total_chars > EMBED_MAX_TOTAL_CHARS:
            raise ValueError(
                f"total text length exceeds maximum of {EMBED_MAX_TOTAL_CHARS} characters"
            )
        return texts


class VerifyPair(BaseModel):
    premise: str
    hypothesis: str

    @field_validator("premise", "hypothesis")
    @classmethod
    def _validate_length(cls, value: str) -> str:
        if len(value) > VERIFY_MAX_TEXT_CHARS:
            raise ValueError(f"text exceeds maximum length of {VERIFY_MAX_TEXT_CHARS} characters")
        return value


class VerifyRequest(BaseModel):
    pairs: list[VerifyPair]

    @field_validator("pairs")
    @classmethod
    def _validate_pairs(cls, pairs: list[VerifyPair]) -> list[VerifyPair]:
        if not pairs:
            raise ValueError("pairs must be a non-empty list")
        if len(pairs) > MAX_BATCH_PAIRS:
            raise ValueError(f"pairs batch exceeds maximum of {MAX_BATCH_PAIRS} items")
        total_chars = sum(len(pair.premise) + len(pair.hypothesis) for pair in pairs)
        if total_chars > VERIFY_MAX_TOTAL_CHARS:
            raise ValueError(
                f"total pair length exceeds maximum of {VERIFY_MAX_TOTAL_CHARS} characters"
            )
        return pairs


@dataclass
class Services:
    arbiter: Arbiter
    clip: Any
    reader: Reader
    docling: DoclingProxy
    device: str
    api_key: str | None
    max_upload_bytes: int
    embed: Any = None
    verify: Any = None
    # Run once the app starts, such as warming the VLM, and when it stops.
    on_start: list[Callable[[], Coroutine[Any, Any, None]]] = field(default_factory=list)
    on_stop: list[Callable[[], Coroutine[Any, Any, None]]] = field(default_factory=list)
    reap_every_s: float = 1.0


def create_app(services: Services) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async def reap() -> None:
            while True:
                await asyncio.sleep(services.reap_every_s)
                await services.arbiter.reap()

        reaper = asyncio.create_task(reap())
        starts = [asyncio.create_task(hook()) for hook in services.on_start]
        try:
            yield
        finally:
            for task in [reaper, *starts]:
                task.cancel()
            for hook in services.on_stop:
                await hook()
            await services.docling.close()

    def require_key(x_api_key: str | None = Header(default=None)) -> None:
        if services.api_key is None:
            return
        if x_api_key is None or not secrets.compare_digest(
            x_api_key.encode(), services.api_key.encode()
        ):
            raise HTTPException(status_code=401, detail="missing or wrong X-Api-Key")

    app = FastAPI(title="hive-reader", version=API_VERSION, lifespan=lifespan)
    keyed = [Depends(require_key)]

    @app.exception_handler(GpuBusy)
    async def gpu_busy(_: Request, error: GpuBusy) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=503,
                            headers={"Retry-After": "30"})

    @app.exception_handler(VlmUnavailable)
    async def vlm_unavailable(_: Request, error: VlmUnavailable) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=503)

    @app.exception_handler(BadPicture)
    async def bad_picture(_: Request, error: BadPicture) -> JSONResponse:
        return JSONResponse({"detail": str(error)}, status_code=422)

    async def picture(upload: UploadFile) -> Any:
        data = await upload.read(services.max_upload_bytes + 1)
        if len(data) > services.max_upload_bytes:
            raise HTTPException(status_code=413,
                                detail=f"picture over {services.max_upload_bytes} bytes")
        return await asyncio.to_thread(decode, data)

    @app.get("/health")
    async def health() -> dict[str, Any]:
        return {"status": "ok", "gpu_resident": services.arbiter.resident()}

    @app.get("/capabilities", dependencies=keyed)
    async def capabilities() -> dict[str, Any]:
        docling = await services.docling.version()
        embed_on = services.embed is not None
        verify_on = services.verify is not None
        endpoints: dict[str, str] = {
            "read_file": "/v1/read/file",
            "picture_classify": "/v1/picture/classify",
            "picture_table": "/v1/picture/table",
            "picture_positions": "/v1/picture/positions",
            "picture_read": "/v1/picture/read",
        }
        if embed_on:
            endpoints["embed"] = "/v1/text/embed"
        if verify_on:
            endpoints["verify"] = "/v1/text/verify"
        return {
            "api_version": API_VERSION,
            "features": {
                "docling": docling is not None,
                "clip": True,
                "paddleocr_vl": True,
                "embed": embed_on,
                "verify": verify_on,
            },
            "versions": {
                "docling": docling,
                "clip": CLIP_MODEL,
                "paddleocr_vl": PADDLEOCR_VL.version,
                "layout": LAYOUT.version,
                "embed": getattr(services.embed, "model_id", EMBED.version) if embed_on else None,
                "verify": (
                    getattr(services.verify, "model_id", VERIFY.version) if verify_on else None
                ),
            },
            "endpoints": endpoints,
            "device": services.device,
        }

    @app.post("/v1/read/file", dependencies=keyed)
    async def read_file(request: Request) -> Response:
        """docling-serve's POST /v1/convert/file, passed through. A document may come as
        file or files; docling-serve takes it as files. Without to_formats the answer
        carries the DoclingDocument JSON (to_formats=json)."""
        files: list[tuple[str, tuple[str, bytes, str]]] = []
        fields: dict[str, list[str]] = {}
        async with request.form() as form:
            for key, value in form.multi_items():
                if isinstance(value, StarletteUpload):
                    files.append(("files", (value.filename or "source", await value.read(),
                                        value.content_type or "application/octet-stream")))
                else:
                    fields.setdefault(key, []).append(value)
        if not files:
            raise HTTPException(status_code=422, detail="no document in the form field 'file'")
        fields.setdefault("to_formats", ["json"])
        try:
            answer = await services.docling.convert(files, fields)
        except httpx.HTTPError as error:
            raise HTTPException(status_code=502,
                                detail=f"docling-serve: {type(error).__name__}") from error
        return Response(answer.content, status_code=answer.status_code,
                        media_type=answer.headers.get("content-type"))

    @app.post("/v1/picture/classify", dependencies=keyed)
    async def classify(file: Picture) -> dict[str, Any]:
        image = await picture(file)
        async with services.arbiter.use("clip"):
            return await services.clip.classify(image)

    @app.post("/v1/picture/table", dependencies=keyed)
    async def table(file: Picture) -> dict[str, Any]:
        return await services.reader.table(await picture(file))

    @app.post("/v1/picture/positions", dependencies=keyed)
    async def positions(file: Picture) -> dict[str, Any]:
        return await services.reader.positions(await picture(file))

    @app.post("/v1/picture/read", dependencies=keyed)
    async def read(file: Picture) -> dict[str, Any]:
        return await services.reader.read(await picture(file))

    @app.post("/v1/text/embed", dependencies=keyed)
    async def embed_text(payload: EmbedRequest) -> dict[str, Any]:
        if services.embed is None:
            raise HTTPException(status_code=503, detail="embed model is not configured")
        async with services.arbiter.use("embed"):
            return await services.embed.embed(payload.texts)

    @app.post("/v1/text/verify", dependencies=keyed)
    async def verify_text(payload: VerifyRequest) -> dict[str, Any]:
        if services.verify is None:
            raise HTTPException(status_code=503, detail="verify model is not configured")
        pairs = [(pair.premise, pair.hypothesis) for pair in payload.pairs]
        async with services.arbiter.use("verify"):
            return await services.verify.verify(pairs)

    return app
