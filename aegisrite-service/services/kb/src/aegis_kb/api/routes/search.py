"""Retrieval endpoints: hybrid search and similar incidents (the AI agent's `retrieve` node and
the console's fix-history screens call these on behalf of a user)."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends

from aegis_kb.api.auth import reader, require_product
from aegis_kb.api.deps import get_services
from aegis_kb.api.schemas import SearchIn, SimilarIn
from aegis_kb.domain import (
    CallerContext,
    SearchRequest,
    SearchResponse,
    SimilarIncident,
    SimilarIncidentRequest,
)
from aegis_kb.services import Services

router = APIRouter(prefix="/api/v1/products/{product_id}/knowledge", tags=["search"])


@router.post("/search", response_model=SearchResponse)
async def search(
    product_id: uuid.UUID,
    body: SearchIn,
    caller: CallerContext = Depends(reader("kb.read")),
    svc: Services = Depends(get_services),
) -> SearchResponse:
    require_product(caller, product_id)
    return await svc.retriever.search(caller, SearchRequest(product_id=product_id, **body.model_dump()))


@router.post("/similar-incidents", response_model=list[SimilarIncident])
async def similar_incidents(
    product_id: uuid.UUID,
    body: SimilarIn,
    caller: CallerContext = Depends(reader("kb.read")),
    svc: Services = Depends(get_services),
) -> list[SimilarIncident]:
    require_product(caller, product_id)
    return await svc.matcher.find(caller, SimilarIncidentRequest(product_id=product_id, **body.model_dump()))
