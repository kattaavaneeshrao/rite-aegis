"""The knowledge base's HTTP client (story 18, decision G11).

kb trusts only a short-lived service token signed by Aegis: it names the caller, the products
it may read, its groups and its scopes (kb TRD 16.1). The client signs one per call with
KB_JWT_SECRET. The base URL comes from .env (KB_BASE_URL); the routes are kb's, fixed here.

It raises for any failure (httpx errors, an answer it can't read); KnowledgeService decides
what to do instead.
"""

import time
import uuid
from typing import Any

import httpx
import jwt

from app.core.config import settings
from app.knowledge.types import KNOWLEDGE_BASE, Passage, PastIncident

SEARCH_ROUTE = "/api/v1/products/{product_id}/knowledge/search"
SIMILAR_INCIDENTS_ROUTE = "/api/v1/products/{product_id}/knowledge/similar-incidents"
TOKEN_SECONDS = 60
# The packs' sources are readable by aegis-ops (packs/<product>/pack.yaml).
READ_GROUPS = ("aegis-ops",)
CONFIDENTIAL = 2  # kb's sensitivity levels: 1 internal, 2 confidential, 3 restricted


def service_token(
    product_id: uuid.UUID,
    subject: str,
    *,
    now: float | None = None,
    scopes: tuple[str, ...] = ("kb.read",),
) -> str:
    issued = int(now if now is not None else time.time())
    claims: dict[str, Any] = {
        "sub": subject,
        "iss": settings.kb_jwt_issuer,
        "aud": settings.kb_jwt_audience,
        "iat": issued,
        "exp": issued + TOKEN_SECONDS,
        "product_ids": [str(product_id)],
        "groups": list(READ_GROUPS),
        "scopes": list(scopes),
        "max_sensitivity": CONFIDENTIAL,
    }
    token: str = jwt.encode(claims, settings.kb_jwt_secret, algorithm="HS256")
    return token


class KnowledgeClient:
    def __init__(
        self,
        *,
        subject: str = "aegis-detection",
        base_url: str | None = None,
        timeout_seconds: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.subject = subject
        self.base_url = base_url or settings.kb_base_url
        self.timeout_seconds = timeout_seconds or settings.kb_timeout_seconds
        self._transport = transport

    async def _post(self, route: str, product_id: uuid.UUID, body: dict[str, Any]) -> Any:
        headers = {"Authorization": f"Bearer {service_token(product_id, self.subject)}"}
        async with httpx.AsyncClient(
            base_url=self.base_url, timeout=self.timeout_seconds, transport=self._transport
        ) as client:
            response = await client.post(
                route.format(product_id=product_id), json=body, headers=headers
            )
        response.raise_for_status()
        return response.json()

    async def search(
        self,
        product_id: uuid.UUID,
        query: str,
        *,
        rule_code: str | None = None,
        entity: str | None = None,
        component: str | None = None,
        top_k: int = 8,
    ) -> list[Passage]:
        body = {
            "query": query[:4000],
            "profile": "fix_suggestion",
            "top_k": top_k,
            "incident": {"rule_id": rule_code, "entity_id": entity, "component": component},
        }
        data = await self._post(SEARCH_ROUTE, product_id, body)
        return [
            Passage(
                citation_id=str(p["citation_id"]),
                source=KNOWLEDGE_BASE,
                kind=str(p["doc_type"]),
                ref=str(p["external_ref"]),
                title=p.get("title"),
                content=str(p["content"]),
                score=float(p["score"]),
                heading=p.get("heading_path") or None,
            )
            for p in data["passages"]
        ]

    async def similar_incidents(
        self,
        product_id: uuid.UUID,
        *,
        rule_code: str | None = None,
        entity: str | None = None,
        component: str | None = None,
        error_text: str | None = None,
        limit: int = 5,
    ) -> list[PastIncident]:
        body = {
            "rule_id": rule_code,
            "entity_id": entity,
            "component": component,
            "error_text": error_text[:4000] if error_text else None,
            "limit": limit,
        }
        data = await self._post(SIMILAR_INCIDENTS_ROUTE, product_id, body)
        return [
            PastIncident(
                ref=str(i["external_ref"]),
                title=i.get("title"),
                summary=str(i["summary"]),
                source=KNOWLEDGE_BASE,
                score=float(i["score"]),
                resolution_type=i.get("resolution_type"),
                outcome=i.get("verification_outcome"),
                reasons=[str(r) for r in i.get("reasons") or []],
                url=i.get("url"),
                seeded=str(i["external_ref"]).startswith("fix:seed-"),
            )
            for i in data
        ]
