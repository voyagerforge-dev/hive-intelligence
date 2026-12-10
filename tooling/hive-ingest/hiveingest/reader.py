"""Unified remote reader HTTP client (v1 contract), with clean fallback to legacy docling-serve.

Speaks the unified reader HTTP API (`GET /capabilities`, `POST /v1/read/file`,
`POST /v1/picture/classify`, `POST /v1/picture/table`, `POST /v1/picture/positions`,
`POST /v1/picture/read`). When `GET /capabilities` returns 404 (a legacy `docling-serve`
endpoint), it falls back cleanly to `GET /version` and exposes Docling-only capabilities.

Security boundaries match `DoclingServe`: no environment proxy (`trust_env=False`), no HTTP
redirects (`follow_redirects=False`), `SSL_CERT_FILE` support via `ssl.create_default_context()`,
optional `X-Api-Key` header, anonymous `source.<fmt>` upload filenames, and RGB PNG normalization
for every picture upload.
"""
from __future__ import annotations

import ssl
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import urlsplit

import httpx

from hiveingest import images
from hiveingest.docling import (
    OLDEST_DOCLING,
    PICTURE_FORMATS,
    TIMEOUT_S,
    Conversion,
    ConversionError,
    ConverterUnavailable,
    DoclingServe,
    _conversion,
    _new_enough,
    _valid,
)

READER_URL_SETTING = "--reader-url"
API_VERSION = "1"
FINISH_REASONS = frozenset({"stop", "length", "repetition"})
CLASSIFY_LABELS = frozenset({"content", "decoration"})
KIND_HINTS = frozenset({"table", "screenshot", "diagram", "photo", "logo"})


@dataclass(frozen=True)
class Capabilities:
    """Features and pinned model versions advertised by the remote reader."""

    api_version: str
    unified: bool
    docling: bool
    clip: bool
    paddleocr_vl: bool
    versions: dict[str, str] = field(default_factory=dict)
    device: str = ""


@dataclass(frozen=True)
class Classification:
    """Result of `POST /v1/picture/classify`."""

    label: str
    probabilities: dict[str, float]
    kind_hint: str
    model: str
    converter: dict[str, str]


@dataclass(frozen=True)
class TableRead:
    """Result of `POST /v1/picture/table`."""

    tables: list[dict[str, Any]]
    layout_regions: list[dict[str, Any]]
    finish_reason: str
    model: str
    converter: dict[str, str]


@dataclass(frozen=True)
class PositionsRead:
    """Result of `POST /v1/picture/positions`."""

    layout_regions: list[dict[str, Any]]
    spans: list[dict[str, Any]]
    finish_reason: str
    model: str
    converter: dict[str, str]


@dataclass(frozen=True)
class PictureRead:
    """Composite result of `POST /v1/picture/read`."""

    tables: list[dict[str, Any]]
    spans: list[dict[str, Any]]
    layout_regions: list[dict[str, Any]]
    finish_reason: str
    model: str
    converter: dict[str, str]


def _bool_feature(features: Mapping[str, Any], name: str) -> bool:
    raw = features.get(name, False)
    if not isinstance(raw, bool):
        raise ConversionError(f"capabilities feature {name!r} must be a boolean")
    return raw


def _finish_reason(body: Mapping[str, Any], endpoint: str) -> str:
    reason = body.get("finish_reason")
    if not isinstance(reason, str) or reason not in FINISH_REASONS:
        raise ConversionError(
            f"{endpoint} returned invalid finish_reason {reason!r}; "
            f"expected one of {', '.join(sorted(FINISH_REASONS))}"
        )
    return reason


def _model_name(body: Mapping[str, Any], endpoint: str, fallback: str = "") -> str:
    raw = body.get("model")
    if raw is None and fallback:
        return fallback
    if not isinstance(raw, str) or not raw.strip():
        raise ConversionError(f"{endpoint} returned no model name")
    return raw.strip()


def _dict_list(body: Mapping[str, Any], key: str, endpoint: str) -> list[dict[str, Any]]:
    raw = body.get(key)
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, dict) for item in raw):
        raise ConversionError(f"{endpoint} field {key!r} must be a list of objects")
    return [dict(cast(dict[str, Any], _valid(item))) for item in raw]


def _validate_spans(raw: object, endpoint: str) -> list[dict[str, Any]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConversionError(f"{endpoint} field 'spans' must be a list")
    spans: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            raise ConversionError(f"{endpoint} span entry must be an object")
        text = item.get("text")
        if not isinstance(text, str):
            raise ConversionError(f"{endpoint} span is missing string 'text'")
        polygon = item.get("polygon")
        if (not isinstance(polygon, list) or len(polygon) < 4
                or not all(
                    isinstance(pt, list) and len(pt) == 2
                    and all(isinstance(coord, int | float) and not isinstance(coord, bool)
                            for coord in pt)
                    for pt in polygon)):
            raise ConversionError(f"{endpoint} span has invalid 'polygon'")
        spans.append({
            **{k: _valid(v) for k, v in item.items() if k not in ("text", "polygon")},
            "text": str(_valid(text)),
            "polygon": [[float(pt[0]), float(pt[1])] for pt in polygon],
        })
    return spans


def _normalize_picture(data: bytes) -> tuple[bytes, str]:
    try:
        return images.for_picture_api(data)
    except Exception as error:
        raise ConversionError(f"picture cannot be normalized to RGB PNG: {error}") from error


class ReaderClient(DoclingServe):
    """Unified remote reader HTTP client with automatic fallback to legacy `docling-serve`."""

    def __init__(
        self,
        url: str,
        api_key: str | None = None,
        timeout_s: float = TIMEOUT_S,
        *,
        setting: str = READER_URL_SETTING,
        transport: httpx.BaseTransport | None = None,
    ):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ConverterUnavailable(
                f"{setting} must be an http or https URL of the reader service, got {url!r}"
            )
        self.url = url.rstrip("/")
        self.shown = parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl().rstrip("/")
        self.timeout_s = timeout_s
        self.setting = setting
        self._headers = {"X-Api-Key": api_key} if api_key else {}
        self._transport = transport
        self._caps: Capabilities | None = None

    def _client(self, timeout_s: float | None = None) -> httpx.Client:
        # Files and pictures go to the configured host and nowhere else: no proxy from the
        # environment and no redirect. SSL_CERT_FILE still names a private certificate authority.
        read_timeout = 120.0 if timeout_s is None else timeout_s
        kwargs: dict[str, Any] = {
            "base_url": self.url,
            "headers": self._headers,
            "trust_env": False,
            "follow_redirects": False,
            "verify": ssl.create_default_context(),
            "timeout": httpx.Timeout(read_timeout, connect=10.0),
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    def _guarded(self, work: Callable[[httpx.Client], Any], *, timeout_s: float | None = None):
        label = "reader" if self.setting == READER_URL_SETTING else "docling-serve"
        try:
            with self._client(timeout_s=timeout_s) as client:
                return work(client)
        except ConversionError as error:
            raise ConversionError(f"{label} at {self.shown}: {error}") from error
        except (httpx.HTTPError, ValueError, OSError) as error:
            raise ConversionError(
                f"{label} at {self.shown}: {type(error).__name__}: {error}"[:400]
            ) from error

    def _probe(self, client: httpx.Client) -> Capabilities:
        response = client.get("/capabilities")
        if response.status_code == 404:
            found = self._checked_version(client)
            return Capabilities(
                api_version="legacy",
                unified=False,
                docling=True,
                clip=False,
                paddleocr_vl=False,
                versions={"docling": found},
                device="",
            )
        body = self._json(response)
        api_version = str(body.get("api_version", ""))
        if api_version != API_VERSION:
            raise ConversionError(
                f"reader capabilities api_version {api_version!r} is not supported "
                f"(expected {API_VERSION!r})"
            )
        features = body.get("features")
        if not isinstance(features, dict):
            raise ConversionError("reader capabilities missing 'features' object")
        versions_raw = body.get("versions")
        if not isinstance(versions_raw, dict):
            raise ConversionError("reader capabilities missing 'versions' object")
        versions = {str(k): str(v) for k, v in versions_raw.items() if v is not None}
        docling_on = _bool_feature(features, "docling")
        clip_on = _bool_feature(features, "clip")
        paddle_on = _bool_feature(features, "paddleocr_vl")
        if docling_on:
            found = versions.get("docling", "")
            if not _new_enough(found):
                raise ConversionError(
                    f"it runs Docling {found or '(unknown)'}, older than {OLDEST_DOCLING}"
                )
        device = str(body.get("device") or "")
        return Capabilities(
            api_version=api_version,
            unified=True,
            docling=docling_on,
            clip=clip_on,
            paddleocr_vl=paddle_on,
            versions=versions,
            device=device,
        )

    def capabilities(self, *, refresh: bool = False) -> Capabilities:
        if self._caps is not None and not refresh:
            return self._caps
        caps = self._guarded(self._probe)
        self._caps = caps
        return caps

    def version(self) -> str:
        caps = self.capabilities()
        if not caps.docling:
            raise ConversionError(f"reader at {self.shown}: docling feature is disabled")
        return caps.versions.get("docling", "")

    def _converter_meta(
        self, caps: Capabilities, endpoint: str, model: str | None = None,
    ) -> dict[str, str]:
        meta: dict[str, str] = {
            "via": "reader",
            "url": self.shown,
            "api_version": caps.api_version,
            "endpoint": endpoint,
        }
        for key, value in sorted(caps.versions.items()):
            if value:
                meta[key] = value
        if model:
            meta["model"] = model
        if caps.device:
            meta["device"] = caps.device
        return meta

    def convert(self, data: bytes, filename: str) -> Conversion:
        caps = self.capabilities()
        if not caps.unified:
            return super().convert(data, filename)
        if not caps.docling:
            raise ConversionError(f"reader at {self.shown}: docling feature is disabled")

        def work(client: httpx.Client) -> Conversion:
            options = {
                "to_formats": "json",
                "image_export_mode": "embedded",
                "do_ocr": "true",
                "do_picture_classification": "true",
                "abort_on_error": "false",
            }
            if filename.rpartition(".")[2] in PICTURE_FORMATS:
                options["force_ocr"] = "true"
            result = self._json(client.post(
                "/v1/read/file",
                files={"file": (filename, data)},
                data=options,
            ))
            raw_doc = result.get("document")
            if isinstance(raw_doc, dict) and "json_content" in raw_doc:
                raw_doc = raw_doc.get("json_content")
            return _conversion(
                raw_doc,
                result.get("status"),
                result.get("errors"),
                self._converter_meta(caps, "/v1/read/file"),
            )

        return self._guarded(work, timeout_s=self.timeout_s)

    def _require_feature(self, feature: str) -> Capabilities:
        caps = self.capabilities()
        if not caps.unified or not getattr(caps, feature, False):
            raise ConversionError(
                f"reader at {self.shown}: feature {feature!r} is not available"
            )
        return caps

    def classify_picture(self, data: bytes) -> Classification:
        caps = self._require_feature("clip")
        png_bytes, _ = _normalize_picture(data)

        def work(client: httpx.Client) -> Classification:
            body = self._json(client.post(
                "/v1/picture/classify",
                files={"file": ("source.png", png_bytes, "image/png")},
            ))
            label = body.get("label")
            if not isinstance(label, str) or label not in CLASSIFY_LABELS:
                raise ConversionError(
                    f"/v1/picture/classify returned invalid label {label!r}"
                )
            probs_raw = body.get("probabilities")
            if not isinstance(probs_raw, dict):
                raise ConversionError("/v1/picture/classify missing 'probabilities' object")
            probs: dict[str, float] = {}
            for key in ("content", "decoration"):
                value = probs_raw.get(key)
                if (not isinstance(value, int | float) or isinstance(value, bool)
                        or not 0.0 <= float(value) <= 1.0):
                    raise ConversionError(
                        f"/v1/picture/classify invalid probability for {key!r}: {value!r}"
                    )
                probs[key] = float(value)
            kind_hint_raw = body.get("kind_hint", "")
            kind_hint = str(kind_hint_raw).strip() if isinstance(kind_hint_raw, str) else ""
            model = _model_name(body, "/v1/picture/classify", caps.versions.get("clip", ""))
            return Classification(
                label=label,
                probabilities=probs,
                kind_hint=kind_hint,
                model=model,
                converter=self._converter_meta(caps, "/v1/picture/classify", model),
            )

        return self._guarded(work)

    def read_picture_table(self, data: bytes) -> TableRead:
        caps = self._require_feature("paddleocr_vl")
        png_bytes, _ = _normalize_picture(data)

        def work(client: httpx.Client) -> TableRead:
            body = self._json(client.post(
                "/v1/picture/table",
                files={"file": ("source.png", png_bytes, "image/png")},
            ))
            finish = _finish_reason(body, "/v1/picture/table")
            tables = _dict_list(body, "tables", "/v1/picture/table")
            regions = _dict_list(body, "layout_regions", "/v1/picture/table")
            model = _model_name(body, "/v1/picture/table", caps.versions.get("paddleocr_vl", ""))
            return TableRead(
                tables=tables,
                layout_regions=regions,
                finish_reason=finish,
                model=model,
                converter=self._converter_meta(caps, "/v1/picture/table", model),
            )

        return self._guarded(work)

    def read_picture_positions(self, data: bytes) -> PositionsRead:
        caps = self._require_feature("paddleocr_vl")
        png_bytes, _ = _normalize_picture(data)

        def work(client: httpx.Client) -> PositionsRead:
            body = self._json(client.post(
                "/v1/picture/positions",
                files={"file": ("source.png", png_bytes, "image/png")},
            ))
            finish = _finish_reason(body, "/v1/picture/positions")
            regions = _dict_list(body, "layout_regions", "/v1/picture/positions")
            spans = _validate_spans(body.get("spans"), "/v1/picture/positions")
            model = _model_name(
                body, "/v1/picture/positions", caps.versions.get("paddleocr_vl", "")
            )
            return PositionsRead(
                layout_regions=regions,
                spans=spans,
                finish_reason=finish,
                model=model,
                converter=self._converter_meta(caps, "/v1/picture/positions", model),
            )

        return self._guarded(work)

    def read_picture(self, data: bytes) -> PictureRead:
        caps = self._require_feature("paddleocr_vl")
        png_bytes, _ = _normalize_picture(data)

        def work(client: httpx.Client) -> PictureRead:
            body = self._json(client.post(
                "/v1/picture/read",
                files={"file": ("source.png", png_bytes, "image/png")},
            ))
            finish = _finish_reason(body, "/v1/picture/read")
            tables = _dict_list(body, "tables", "/v1/picture/read")
            spans = _validate_spans(body.get("spans"), "/v1/picture/read")
            regions = _dict_list(body, "layout_regions", "/v1/picture/read")
            model = _model_name(body, "/v1/picture/read", caps.versions.get("paddleocr_vl", ""))
            return PictureRead(
                tables=tables,
                spans=spans,
                layout_regions=regions,
                finish_reason=finish,
                model=model,
                converter=self._converter_meta(caps, "/v1/picture/read", model),
            )

        return self._guarded(work)
