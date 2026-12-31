"""Liveness, readiness and metrics (unauthenticated; expose them on the cluster network only)."""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any

from fastapi import APIRouter, Depends, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from aegis_kb.api.deps import get_services
from aegis_kb.api.schemas import ReadyOut
from aegis_kb.observability import REGISTRY
from aegis_kb.services import Services

router = APIRouter(tags=["ops"])


@router.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz", response_model=ReadyOut, responses={503: {"model": ReadyOut}})
async def readyz(response: Response, svc: Services = Depends(get_services)) -> ReadyOut:
    """Ready when the stores answer. The reranker is optional: without it search degrades, it does not stop."""

    async def check(name: str, coro: Coroutine[Any, Any, bool]) -> tuple[str, str]:
        ok: bool
        try:
            ok = await asyncio.wait_for(coro, timeout=3)
        except Exception:
            ok = False
        return name, "ok" if ok else "down"

    checks = dict(
        await asyncio.gather(
            check("postgres", svc.repo.health()),
            check("vector_store", svc.store.health()),
            check("object_store", svc.objects.health()),
            check("embedding", _model_health(svc.embedder)),
            *([check("reranker", _model_health(svc.reranker))] if svc.reranker is not None else []),
        )
    )
    required_down = [k for k, v in checks.items() if v != "ok" and k != "reranker"]
    if required_down:
        response.status_code = 503
    status = "ready" if not required_down else "not_ready"
    if not required_down and checks.get("reranker") == "down":
        status = "degraded"
    return ReadyOut(status=status, checks=checks)


async def _model_health(model: object) -> bool:
    inner = getattr(model, "inner", model)  # CachedEmbedder wraps the real client
    probe = getattr(inner, "health", None)
    return True if probe is None else bool(await probe())


@router.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)
