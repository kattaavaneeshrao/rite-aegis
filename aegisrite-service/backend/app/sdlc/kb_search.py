"""Knowledge-base search for the SDLC agents: `POST /sdlc/knowledge-base/search`.

Backed by Aegis's own kb client (`app.knowledge.client.KnowledgeClient.search`), the same search the
Detect agent uses, but a kb failure raises `KnowledgeBaseUnavailableError` (the route answers 503)
instead of falling back to the catalog: the SDLC agents tolerate an error and carry on without.

`app_id` is an Aegis product key (RITESYNC) or the repository the SDLC service works in
(`owner/name`, as the service sends it), which SDLC_REPOSITORIES maps to its products; without
one, every registered product is searched.
"""

import asyncio
import uuid
from typing import Annotated

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.knowledge.client import KnowledgeClient
from app.knowledge.types import Passage
from app.models.product import Product
from app.services import code_repository

QUERY_CHARS = 4000
FIX_KINDS = {"fix", "incident"}


class KbSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    app_id: Annotated[str, StringConstraints(max_length=64)] | None = None
    error_signature: Annotated[str, StringConstraints(max_length=2000)] | None = None
    query: Annotated[str, StringConstraints(min_length=1, max_length=QUERY_CHARS)]
    top_k: int = Field(default=5, ge=1, le=20)


class KbSearchHit(BaseModel):
    id: str
    title: str
    summary: str
    cause: str | None = None
    fix: str | None = None
    pr_url: str | None = None
    score: float


class KbSearchData(BaseModel):
    results: list[KbSearchHit]


class KnowledgeBaseUnavailableError(Exception):
    """The knowledge base could not answer."""


def _hit(p: Passage) -> KbSearchHit:
    return KbSearchHit(
        id=p.ref if not p.heading else f"{p.ref}#{p.heading}",
        title=p.title or p.heading or p.ref,
        summary=p.content[:1000],
        fix=p.content if p.kind in FIX_KINDS else None,
        score=p.score or 0.0,
    )


def product_keys(app_id: str) -> set[str]:
    """The product keys `app_id` names: itself, or the products whose repository from the
    SDLC_REPOSITORIES env is `app_id` written `owner/name`. (Repositories set in the console are
    added by `SdlcKnowledgeSearch._products`.)"""
    wanted = app_id.strip()
    keys = {wanted.upper()}
    for key, repository in settings.sdlc_repositories.items():
        if f"{repository.owner}/{repository.name}".lower() == wanted.lower():
            keys.add(key.upper())
    return keys


class SdlcKnowledgeSearch:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        client: KnowledgeClient | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.client = client or KnowledgeClient(subject="aegis-sdlc")
        self.timeout_seconds = timeout_seconds or settings.kb_timeout_seconds

    async def _products(self, app_id: str | None) -> list[uuid.UUID]:
        stmt = select(Product.id)
        async with self.session_factory() as session:
            if app_id is not None:
                keys = product_keys(app_id) | await code_repository.product_keys_for(
                    session, app_id.strip()
                )
                stmt = stmt.where(Product.key.in_(keys))
            return list((await session.execute(stmt)).scalars())

    async def search(self, request: KbSearchRequest) -> KbSearchData:
        text = request.query
        if request.error_signature:
            text = f"{text}\n{request.error_signature}"
        product_ids = await self._products(request.app_id)
        try:
            found = await asyncio.wait_for(
                asyncio.gather(
                    *(
                        self.client.search(pid, text[:QUERY_CHARS], top_k=request.top_k)
                        for pid in product_ids
                    )
                ),
                timeout=self.timeout_seconds,
            )
        except (TimeoutError, httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            raise KnowledgeBaseUnavailableError(type(exc).__name__) from exc
        hits = sorted((_hit(p) for ps in found for p in ps), key=lambda h: -h.score)
        return KbSearchData(results=hits[: request.top_k])
