"""The knowledge tools the Detect agent calls (story 18, decision G11).

- `search_rules`: catalog entries and runbook passages for a candidate, from kb. When kb is
  slow (KB_TIMEOUT_SECONDS), down, or finds nothing relevant, the catalog files answer, and the
  result says so ("knowledge base unavailable"), so the decision can note it.
- `past_incidents`: kb's similar incidents, plus Aegis's own incidents of the same rule or
  entity from Postgres, which are always included. When kb can't answer, the pack's past fixes
  for the rule stand in for kb's (story 24).

Neither raises for a kb problem.
"""

import asyncio
import logging
import uuid

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.metrics import KB_CALLS
from app.knowledge.client import KnowledgeClient
from app.knowledge.fallback import (
    CatalogSearch,
    past_fixes_from_pack,
    past_incidents_from_database,
)
from app.knowledge.types import CATALOG, KB_UNAVAILABLE, Knowledge, PastIncident, PastIncidents
from app.models.product import Product

logger = logging.getLogger(__name__)
NOTHING_RELEVANT = "no relevant knowledge-base passages"


def _failure(exc: BaseException) -> str:
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(exc, httpx.HTTPStatusError):
        return "error_status"
    if isinstance(exc, httpx.HTTPError):
        return "unreachable"
    return "bad_response"


_KB_FAILURES = (TimeoutError, httpx.HTTPError, KeyError, TypeError, ValueError)


class KnowledgeService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        client: KnowledgeClient | None = None,
        catalog: CatalogSearch | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.client = client or KnowledgeClient()
        self.catalog = catalog or CatalogSearch()
        self.timeout_seconds = timeout_seconds or settings.kb_timeout_seconds
        self._product_ids: dict[str, uuid.UUID] = {}

    async def product_id(self, product: str) -> uuid.UUID | None:
        """kb knows a product by its Aegis registry id."""
        key = product.upper()
        if key not in self._product_ids:
            async with self.session_factory() as session:
                found = (
                    await session.execute(select(Product.id).where(Product.key == key))
                ).scalar_one_or_none()
            if found is None:
                return None
            self._product_ids[key] = found
        return self._product_ids[key]

    async def search_rules(
        self,
        product: str,
        query: str,
        *,
        rule_code: str | None = None,
        entity: str | None = None,
        component: str | None = None,
    ) -> Knowledge:
        def from_catalog(note: str) -> Knowledge:
            passages = self.catalog.search(product, query, rule_code=rule_code, component=component)
            return Knowledge(passages=passages, source=CATALOG, note=note)

        product_id = await self.product_id(product)
        if product_id is None:
            return from_catalog(f"{product} is not in the product registry")
        try:
            passages = await asyncio.wait_for(
                self.client.search(
                    product_id, query, rule_code=rule_code, entity=entity, component=component
                ),
                timeout=self.timeout_seconds,
            )
        except _KB_FAILURES as exc:
            KB_CALLS.labels("search", _failure(exc)).inc()
            logger.warning(
                "Knowledge base search failed (%s: %s); using the catalog",
                type(exc).__name__,
                exc or "no message",
            )
            return from_catalog(KB_UNAVAILABLE)
        if not passages:
            KB_CALLS.labels("search", "empty").inc()
            return from_catalog(NOTHING_RELEVANT)
        KB_CALLS.labels("search", "ok").inc()
        return Knowledge(passages=passages)

    async def past_incidents(
        self,
        product: str,
        *,
        rule_code: str | None = None,
        entity: str | None = None,
        component: str | None = None,
        error_text: str | None = None,
        limit: int = 5,
    ) -> PastIncidents:
        product_id = await self.product_id(product)
        if product_id is None:
            return PastIncidents(note=f"{product} is not in the product registry")
        async with self.session_factory() as session:
            own = await past_incidents_from_database(
                session, product_id, rule_code=rule_code, entity=entity, limit=limit
            )
        note: str | None = None
        similar: list[PastIncident] = []
        try:
            similar = await asyncio.wait_for(
                self.client.similar_incidents(
                    product_id,
                    rule_code=rule_code,
                    entity=entity,
                    component=component,
                    error_text=error_text,
                    limit=limit,
                ),
                timeout=self.timeout_seconds,
            )
            KB_CALLS.labels("similar_incidents", "ok" if similar else "empty").inc()
        except _KB_FAILURES as exc:
            KB_CALLS.labels("similar_incidents", _failure(exc)).inc()
            logger.warning(
                "Knowledge base similar-incident search failed (%s: %s)",
                type(exc).__name__,
                exc or "no message",
            )
            note = KB_UNAVAILABLE
            similar = past_fixes_from_pack(product, rule_code, limit)
        seen = {incident.ref for incident in similar}
        merged = similar + [incident for incident in own if incident.ref not in seen]
        return PastIncidents(incidents=merged[: limit * 2], note=note)
