"""REST/OpenAPI door over the OKF resolver."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, ConfigDict

from hive.core.corpus import require_dir
from hive.serve import metrics, search_index, tools
from hive.serve.resolver import get_card
from hive.serve.semantic import SemanticLayer


class ResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[str]
    depth: int = 1
    query: str | None = None


def build_rest_router(settings, semantic=None, prebuilt=None) -> APIRouter:
    router = APIRouter()
    cdir = require_dir(settings.concepts_dir, setting="CONCEPTS_DIR",
                       what="the concept cards this server serves")
    # Same optional System One semantic layer as the MCP door, so an HTTP consumer sees the
    # same ranking (and the same honest "jev"/"deterministic_fallback" label) rather than a
    # quietly different one.
    # None with no key: keyless, and `/find_concepts` returns the bare list it always has.
    if semantic is None:
        semantic = SemanticLayer.from_settings(settings)
    if prebuilt is None:
        prebuilt = search_index.require_index(settings.index_path)

    @router.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True}

    @router.get("/metrics")
    def prometheus_metrics() -> PlainTextResponse:
        body, content_type = metrics.render()
        return PlainTextResponse(body, media_type=content_type)

    @router.get("/concepts")
    def concepts(product: str | None = None) -> list[dict]:
        return tools.list_concepts(cdir, product=product, prebuilt=prebuilt)

    @router.get("/find_concepts")
    def find_concepts(q: str, product: str | None = None, limit: int = 20) -> list[dict] | dict:
        return tools.find_concepts(cdir, q, product=product, limit=limit, semantic=semantic,
                                   records_dir=settings.records_dir or None,
                                   prebuilt=prebuilt)

    @router.get("/card/{card_id:path}")
    def card(card_id: str) -> dict:
        if get_card(cdir, card_id) is None:
            raise HTTPException(status_code=404, detail=f"no card '{card_id}'")
        return {"id": card_id, "markdown": tools.get_card_text(cdir, card_id, prebuilt=prebuilt)}

    @router.post("/resolve")
    def resolve(req: ResolveRequest) -> dict:
        return tools.resolve_cards(cdir, req.ids, depth=req.depth,
                                   max_cards=settings.max_cards, max_chars=settings.max_chars,
                                   query=req.query, prebuilt=prebuilt)

    return router
