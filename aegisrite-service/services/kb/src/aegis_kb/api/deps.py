"""Shared FastAPI dependencies and small helpers for the routes."""

from __future__ import annotations

import uuid

from fastapi import Request, Response

from aegis_kb.domain import Source
from aegis_kb.errors import NotFound, PreconditionFailed, PreconditionRequired
from aegis_kb.services import Services


def get_services(request: Request) -> Services:
    svc: Services = request.app.state.services
    return svc


def etag_of(source: Source) -> str:
    return f'W/"{int(source.updated_at.timestamp() * 1_000_000)}"'


def check_if_match(request: Request, source: Source) -> None:
    """Configuration edits are optimistic-concurrency controlled (TRD 15.1)."""
    sent = request.headers.get("if-match", "").strip()
    if not sent:
        raise PreconditionRequired("send If-Match with the ETag you read")
    if sent != etag_of(source) and sent != "*":
        raise source_changed()


def source_changed() -> PreconditionFailed:
    return PreconditionFailed("the source was changed by someone else; read it again")


async def load_source(svc: Services, product_id: uuid.UUID, source_id: uuid.UUID) -> Source:
    source = await svc.repo.get_source(product_id, source_id)
    if source is None:
        raise NotFound("knowledge source not found")
    return source


def set_etag(response: Response, source: Source) -> None:
    response.headers["ETag"] = etag_of(source)


def csv(value: str | None) -> list[str]:
    return [v.strip() for v in (value or "").split(",") if v.strip()]
