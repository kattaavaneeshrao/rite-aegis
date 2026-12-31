"""Managing an application's knowledge in the knowledge base (story A-05): the runbooks and manuals
an Admin uploads in the console, and the fault documents a pack import or a rule saved in the
Catalog sends.

The documents are kb's: the backend only relays what an Admin does, with a service token that
may write for that one application (kb's `kb.write`). Every document is readable by aegis-ops,
the group the agents search as (app.knowledge.client). Failures raise KnowledgeAdminError with
kb's reason.
"""

import hashlib
import json
import uuid
from typing import Any

import httpx

from app.core.config import settings
from app.knowledge.client import READ_GROUPS, service_token

DOCUMENTS_ROUTE = "/api/v1/products/{product_id}/knowledge/documents"
RECORDS_ROUTE = "/api/v1/products/{product_id}/knowledge/records"
SUBJECT = "aegis-console"
# Uploads are internal (kb's sensitivity 1); their redaction still runs in kb.
SENSITIVITY = 1
UPLOAD_TYPES = ("runbook", "manual")
# What kb answers for a record it has taken (indexed now, or the same as before).
FIX_PUSHED = ("indexed", "unchanged", "acl_updated")
SEVERITY = {"CRITICAL": "critical", "HIGH": "high", "MEDIUM": "medium", "LOW": "low"}


def _digest(record: dict[str, Any]) -> str:
    """A short fingerprint of a record's content, for an Idempotency-Key."""
    return hashlib.sha256(json.dumps(record, sort_keys=True, default=str).encode()).hexdigest()[:24]


class KnowledgeAdminError(Exception):
    """kb couldn't do it: unreachable, or it refused (the message says why)."""


def _reason(response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return f"HTTP {response.status_code}"
    if isinstance(body, dict):
        error = body.get("error") if isinstance(body.get("error"), dict) else body
        detail = error.get("message") or error.get("detail") if isinstance(error, dict) else None
        if detail:
            return str(detail)
    return f"HTTP {response.status_code}"


class KnowledgeAdmin:
    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def _call(
        self,
        method: str,
        route: str,
        product_id: uuid.UUID,
        *,
        idempotency_key: str | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        token = service_token(product_id, SUBJECT, scopes=("kb.read", "kb.write"))
        headers = {"Authorization": f"Bearer {token}"}
        if idempotency_key:
            # kb refuses a write without one; a retry with the same key gets the stored answer.
            headers["Idempotency-Key"] = idempotency_key
        try:
            async with httpx.AsyncClient(
                base_url=settings.kb_base_url,
                timeout=max(settings.kb_timeout_seconds, 30.0),
                transport=self._transport,
            ) as client:
                response = await client.request(
                    method,
                    route.format(product_id=product_id),
                    headers=headers,
                    **kwargs,
                )
        except httpx.HTTPError as exc:
            raise KnowledgeAdminError(
                f"The knowledge base can't be reached ({type(exc).__name__})"
            ) from exc
        if response.status_code >= 400:
            raise KnowledgeAdminError(f"The knowledge base refused: {_reason(response)}")
        return response

    async def documents(self, product_id: uuid.UUID) -> list[dict[str, Any]]:
        """Every document of the application's, newest kb pages first."""
        found: list[dict[str, Any]] = []
        cursor: str | None = None
        while True:
            params: dict[str, Any] = {"limit": 200}
            if cursor:
                params["cursor"] = cursor
            page = (await self._call("GET", DOCUMENTS_ROUTE, product_id, params=params)).json()
            found += page.get("items") or []
            cursor = page.get("next_cursor")
            if not cursor or len(found) >= 2000:
                return found

    async def upload(
        self,
        product_id: uuid.UUID,
        *,
        filename: str,
        content: bytes,
        content_type: str | None,
        doc_type: str,
        title: str | None,
    ) -> dict[str, Any]:
        data = {
            "acl_groups": ",".join(READ_GROUPS),
            "sensitivity": str(SENSITIVITY),
            "doc_type": doc_type,
            "external_ref": f"upload:{filename}",
        }
        if title:
            data["title"] = title
        files = {"file": (filename, content, content_type or "application/octet-stream")}
        result: dict[str, Any] = (
            await self._call(
                "POST",
                DOCUMENTS_ROUTE,
                product_id,
                idempotency_key=f"upload:{uuid.uuid4()}",
                data=data,
                files=files,
            )
        ).json()
        return result

    async def delete(self, product_id: uuid.UUID, document_id: uuid.UUID) -> None:
        await self._call("DELETE", DOCUMENTS_ROUTE + f"/{document_id}", product_id)

    async def push_fix(self, product_id: uuid.UUID, record: dict[str, Any]) -> None:
        """Send one approved fix record (kb's `fix` kind: fix_id, title, root_cause, resolution,
        resolution_type, verification_outcome, ...), so the agents find it as a past fix. kb answers
        200 with one result per record, so a record it refused (`rejected`, `failed`, `dead`,
        `quarantined`) raises like an unreachable kb."""
        response = await self._call(
            "POST",
            RECORDS_ROUTE,
            product_id,
            # The same record sent again (a retry) is the same command; an edited one is a new one.
            idempotency_key=f"fix:{record.get('fix_id')}:{_digest(record)}",
            json={
                "kind": "fix",
                "acl_groups": list(READ_GROUPS),
                "sensitivity": SENSITIVITY,
                "records": [record],
            },
        )
        try:
            results = response.json().get("results") or []
        except ValueError as exc:
            raise KnowledgeAdminError("The knowledge base's answer could not be read") from exc
        for result in results:
            if result.get("outcome") not in FIX_PUSHED:
                reason = result.get("reason") or result.get("outcome") or "no reason given"
                raise KnowledgeAdminError(f"The knowledge base did not take the record: {reason}")

    async def push_faults(self, product_id: uuid.UUID, faults: list[dict[str, Any]]) -> int:
        """Send fault documents (catalog items) to kb, so the agents find them. Returns how many."""
        sent = 0
        for start in range(0, len(faults), 200):
            batch = faults[start : start + 200]
            await self._call(
                "POST",
                RECORDS_ROUTE,
                product_id,
                # One command per push: the batch may be sent again after kb's data was cleared.
                idempotency_key=f"catalog:{uuid.uuid4()}",
                json={
                    "kind": "catalog",
                    "acl_groups": list(READ_GROUPS),
                    "sensitivity": SENSITIVITY,
                    "records": batch,
                },
            )
            sent += len(batch)
        return sent


def fault_of_rule(rule: Any) -> dict[str, Any]:
    """A rule saved in the Catalog as a fault document, as the fault catalog writes them."""
    item: dict[str, Any] = {
        "kind": "fault",
        "item_id": rule.code,
        "title": rule.name,
        "description": rule.signature,
        "component": rule.component,
        "severity": SEVERITY.get(rule.default_priority, "medium"),
        "tier": rule.default_tier,
    }
    if rule.detection:
        item["detection"] = rule.detection
    if rule.action_plan:
        item["action_plan"] = rule.action_plan
    return item
