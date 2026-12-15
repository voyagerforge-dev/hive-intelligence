"""Docling, the main reader: docling-serve at the configured URL, else Docling on this machine.

Both return the whole DoclingDocument JSON. A conversion records where it ran, and when it fell
back to this machine it records why. Nothing here imports Docling: the local conversion runs in
a process of its own (`docling_local.py`), so that the base package stays small, a crash in a
native library costs one file, and nothing Docling prints can reach the MCP protocol.
"""
from __future__ import annotations

import json
import re
import ssl
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import httpx

if TYPE_CHECKING:
    from hiveingest.reader import (
        Capabilities,
        Classification,
        NliScore,
        PositionsRead,
        TableRead,
    )

# The oldest release that is used, on a server and on this machine. docling-serve 1.41.0 ships it.
OLDEST_DOCLING = "2.155.0"
LOCAL_EXTRA = "vf-hive-ingest[local-docling]"
URL_SETTING = "--docling-url"
# A file that is itself a picture: all of it is read by OCR.
PICTURE_FORMATS = frozenset({"png", "jpeg", "tiff", "bmp", "webp"})
# One document, from the upload to the result.
TIMEOUT_S = 1800.0
_POLL_WAIT_S = 10.0
_POLL_PAUSE_S = 0.2


class ConverterUnavailable(RuntimeError):
    """There is no Docling to convert with. The run is refused before it touches a file."""


class ConversionError(RuntimeError):
    """This file was not converted."""


@dataclass(frozen=True)
class Conversion:
    document: dict
    status: str
    errors: tuple[str, ...]
    converter: dict[str, str]


def _release(text: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", text)[:3])


def _new_enough(found: str) -> bool:
    return _release(found) >= _release(OLDEST_DOCLING)


_SURROGATE = re.compile("[\ud800-\udfff]")


def _valid(value: object) -> object:
    """Every string as valid Unicode: a half of a surrogate pair cannot be written or sent."""
    if isinstance(value, str):
        return _SURROGATE.sub("\ufffd", value)
    if isinstance(value, list):
        return [_valid(item) for item in value]
    if isinstance(value, dict):
        return {key: _valid(item) for key, item in value.items()}
    return value


def _conversion(document: object, status: object, errors: object,
                converter: dict[str, str]) -> Conversion:
    listed = tuple(
        str(e.get("error_message", e) if isinstance(e, dict) else e)[:300]
        for e in (errors if isinstance(errors, list) else []))
    if status not in ("success", "partial_success"):
        raise ConversionError(f"Docling reported {status}: {'; '.join(listed) or 'no reason'}")
    if not isinstance(document, dict) or document.get("schema_name") != "DoclingDocument":
        raise ConversionError("Docling returned no DoclingDocument")
    if _release(str(document.get("version")))[:1] != (1,):
        raise ConversionError(
            f"DoclingDocument version {document.get('version')} is not one this package reads")
    return Conversion(_valid(document), str(status), listed, converter)  # type: ignore[arg-type]


class DoclingServe:
    def __init__(self, url: str, api_key: str | None = None, timeout_s: float = TIMEOUT_S):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ConverterUnavailable(
                f"{URL_SETTING} must be an http or https URL of docling-serve, got {url!r}")
        self.url = url.rstrip("/")
        # What goes into a record, which never holds a password written into the URL.
        self.shown = parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl().rstrip("/")
        self.timeout_s = timeout_s
        self._headers = {"X-Api-Key": api_key} if api_key else {}

    def _client(self) -> httpx.Client:
        # The files go to the configured host and nowhere else: no proxy from the environment
        # and no redirect. SSL_CERT_FILE still names a private certificate authority.
        return httpx.Client(
            base_url=self.url, headers=self._headers, trust_env=False, follow_redirects=False,
            verify=ssl.create_default_context(), timeout=httpx.Timeout(120.0, connect=10.0))

    def _json(self, response: httpx.Response) -> dict:
        if response.status_code != 200:
            raise ConversionError(
                f"HTTP {response.status_code} from {response.request.url.path}: "
                f"{response.text[:200]}")
        body = response.json()
        if not isinstance(body, dict):
            raise ConversionError(f"unexpected reply from {response.request.url.path}")
        return body

    def _checked_version(self, client: httpx.Client) -> str:
        found = str(self._json(client.get("/version")).get("docling", ""))
        if not _new_enough(found):
            raise ConversionError(
                f"it runs Docling {found or '(unknown)'}, older than {OLDEST_DOCLING}")
        return found

    def _guarded(self, work: Callable[[httpx.Client], object]):
        try:
            with self._client() as client:
                return work(client)
        except ConversionError as error:
            raise ConversionError(f"docling-serve at {self.shown}: {error}") from error
        except (httpx.HTTPError, ValueError, OSError) as error:
            raise ConversionError(
                f"docling-serve at {self.shown}: {type(error).__name__}: {error}"[:400]) from error

    def version(self) -> str:
        return self._guarded(self._checked_version)

    def convert(self, data: bytes, filename: str) -> Conversion:
        def work(client: httpx.Client) -> Conversion:
            found = self._checked_version(client)
            deadline = time.monotonic() + self.timeout_s
            # The asynchronous API: the synchronous one gives up after two minutes.
            options = {"to_formats": "json", "image_export_mode": "embedded", "do_ocr": "true",
                       "do_picture_classification": "true", "abort_on_error": "false"}
            if filename.rpartition(".")[2] in PICTURE_FORMATS:
                options["force_ocr"] = "true"
            task = self._json(client.post(
                "/v1/convert/file/async", files={"files": (filename, data)}, data=options))
            task_id = str(task["task_id"])
            while task.get("task_status") in ("pending", "started"):
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ConversionError(f"task {task_id} did not finish in {self.timeout_s:g}s")
                time.sleep(min(_POLL_PAUSE_S, left))
                task = self._json(client.get(
                    f"/v1/status/poll/{task_id}", params={"wait": min(_POLL_WAIT_S, left)}))
            if task.get("task_status") not in ("success", "partial_success"):
                raise ConversionError(
                    f"task {task.get('task_status')}: {task.get('error_message') or 'no reason'}")
            result = self._json(client.get(f"/v1/result/{task_id}"))
            if "document" not in result:
                raise ConversionError(f"task {task_id} failed: {json.dumps(result)[:300]}")
            return _conversion(
                (result.get("document") or {}).get("json_content"), result.get("status"),
                result.get("errors"),
                {"via": "docling-serve", "url": self.shown, "docling": found})

        return self._guarded(work)


def _installed() -> str | None:
    try:
        return version("docling")
    except PackageNotFoundError:
        return None


class LocalDocling:
    def __init__(self, command: Sequence[str] | None = None,
                 version: Callable[[], str | None] = _installed, timeout_s: float = TIMEOUT_S):
        self.command = list(command or (sys.executable, "-P", "-m", "hiveingest.docling_local"))
        self._version = version
        self.timeout_s = timeout_s

    def version(self) -> str:
        found = self._version()
        if found is None:
            raise ConversionError(f"local Docling is not installed: install {LOCAL_EXTRA}")
        if not _new_enough(found):
            raise ConversionError(
                f"local Docling {found} is older than {OLDEST_DOCLING}: install {LOCAL_EXTRA}")
        return found

    def convert(self, data: bytes, filename: str) -> Conversion:
        found = self.version()
        with tempfile.TemporaryDirectory(prefix="hive-ingest-docling-") as scratch:
            source, target = Path(scratch) / filename, Path(scratch) / "result.json"
            source.write_bytes(data)
            try:
                run = subprocess.run(
                    [*self.command, str(source), str(target)], cwd=scratch, capture_output=True,
                    stdin=subprocess.DEVNULL, timeout=self.timeout_s, check=False)
                if run.returncode != 0:
                    said = run.stderr.decode("utf-8", "replace").strip().splitlines()
                    raise ConversionError(
                        f"local Docling exited {run.returncode}: {(said or ['no message'])[-1]}"
                        [:400])
                result = json.loads(target.read_bytes())
            except subprocess.TimeoutExpired as error:
                raise ConversionError(
                    f"local Docling did not finish in {self.timeout_s:g}s") from error
            except (OSError, ValueError) as error:
                raise ConversionError(f"local Docling gave no result: {error}"[:400]) from error
        return _conversion(result.get("document"), result.get("status"), result.get("errors"),
                           {"via": "local", "docling": found})


class DoclingReader:
    """The server first, then this machine."""

    def __init__(self, serve: DoclingServe | None = None, local: LocalDocling | None = None):
        self.serve = serve
        self.local = local or LocalDocling()

    def require(self) -> None:
        """Refuse when neither place can convert."""
        setting = getattr(self.serve, "setting", URL_SETTING)
        reasons = [f"no docling-serve URL is configured ({URL_SETTING})"]
        if self.serve is not None:
            try:
                self.serve.version()
                return
            except ConversionError as error:
                reasons = [f"{error} (from {setting})"]
        try:
            self.local.version()
        except ConversionError as error:
            raise ConverterUnavailable(
                f"no Docling to convert with: {'; '.join([*reasons, str(error)])}. Give "
                f"{setting}, or install {LOCAL_EXTRA}.") from error

    def capabilities(self, *, refresh: bool = False) -> Capabilities | None:
        """Return remote reader capabilities, or None when no remote server answers."""
        if self.serve is None or not hasattr(self.serve, "capabilities"):
            return None
        try:
            return self.serve.capabilities(refresh=refresh)  # type: ignore[no-any-return]
        except ConversionError:
            return None

    def is_unified(self) -> bool:
        """Whether the configured remote endpoint speaks the unified reader v1 API."""
        caps = self.capabilities()
        return bool(caps and caps.unified)

    def uses_reader_url(self) -> bool:
        """Whether the server was given as `--reader-url`. Refuses when it does not answer."""
        if (self.serve is None or not hasattr(self.serve, "capabilities")
                or getattr(self.serve, "setting", URL_SETTING) == URL_SETTING):
            return False
        try:
            self.serve.capabilities(refresh=True)
        except ConversionError as error:
            raise ConverterUnavailable(
                f"{error}. Nothing was decided: run again when the reader answers.") from error
        return True

    def has_feature(self, name: str) -> bool:
        """Whether the configured remote reader advertises optional feature `name`."""
        caps = self.capabilities()
        return bool(caps and caps.unified and getattr(caps, name, False))

    def classify_picture(self, data: bytes) -> Classification:
        if self.serve is None or not hasattr(self.serve, "classify_picture"):
            raise ConversionError("no unified reader with CLIP is configured")
        return self.serve.classify_picture(data)  # type: ignore[no-any-return]

    def read_picture_table(self, data: bytes) -> TableRead:
        if self.serve is None or not hasattr(self.serve, "read_picture_table"):
            raise ConversionError("no unified reader with PaddleOCR-VL is configured")
        return self.serve.read_picture_table(data)  # type: ignore[no-any-return]

    def read_picture_positions(self, data: bytes) -> PositionsRead:
        if self.serve is None or not hasattr(self.serve, "read_picture_positions"):
            raise ConversionError("no unified reader with PaddleOCR-VL is configured")
        return self.serve.read_picture_positions(data)  # type: ignore[no-any-return]

    def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        if self.serve is None or not hasattr(self.serve, "embed_texts"):
            raise ConversionError("no unified reader with text embeddings is configured")
        return self.serve.embed_texts(texts)  # type: ignore[no-any-return]

    def verify_pairs(self, pairs: Sequence[tuple[str, str]]) -> list[NliScore]:
        if self.serve is None or not hasattr(self.serve, "verify_pairs"):
            raise ConversionError("no unified reader with NLI verification is configured")
        return self.serve.verify_pairs(pairs)  # type: ignore[no-any-return]

    def convert(self, data: bytes, fmt: str) -> Conversion:
        self.require()
        # The file's own name stays on this machine.
        filename = f"source.{fmt}"
        reason = "no docling-serve URL is configured"
        if self.serve is not None:
            try:
                return self.serve.convert(data, filename)
            except ConversionError as error:
                reason = str(error)
        try:
            result = self.local.convert(data, filename)
        except ConversionError as error:
            raise ConversionError(f"{reason}; {error}") from error
        return Conversion(result.document, result.status, result.errors,
                          {**result.converter, "fallback_reason": reason})
