"""docling-serve, reached over the Docker bridge it shares with this service."""

from __future__ import annotations

import logging

import httpx

log = logging.getLogger("hive_reader.docling")

# docling-serve waits up to 1800 s for a synchronous conversion.
CONVERT_TIMEOUT_S = 1860.0


class DoclingProxy:
    def __init__(self, url: str, transport: httpx.AsyncBaseTransport | None = None):
        # Files go to docling-serve and nowhere else: no proxy from the environment and no
        # redirects followed.
        self.client = httpx.AsyncClient(
            base_url=url,
            transport=transport,
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(CONVERT_TIMEOUT_S, connect=10),
        )

    async def version(self) -> str | None:
        """The Docling release docling-serve runs, or None when it does not answer."""
        try:
            response = await self.client.get("/version", timeout=10)
            response.raise_for_status()
            found = response.json().get("docling")
        except (httpx.HTTPError, ValueError, AttributeError) as error:
            log.warning("docling-serve /version failed: %s", error)
            return None
        return str(found) if found else None

    async def convert(
        self,
        files: list[tuple[str, tuple[str, bytes, str]]],
        fields: dict[str, list[str]],
    ) -> httpx.Response:
        return await self.client.post("/v1/convert/file", files=files, data=fields)

    async def close(self) -> None:
        await self.client.aclose()
