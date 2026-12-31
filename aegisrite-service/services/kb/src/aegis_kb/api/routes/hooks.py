"""Signed inbound webhooks (TRD 15.4): a source system tells us something changed.

Request:  POST /hooks/kb/{product_id}/{source_id}
Headers:  X-Aegis-Timestamp: <unix seconds, within 5 minutes>
          X-Aegis-Delivery:  <unique delivery id>
          X-Aegis-Signature: sha256=<hex HMAC-SHA256 of "<timestamp>.<raw body>" with the secret>

A valid delivery queues a sync of the source (coalesced with any run already queued). The
secret is `AEGIS_KB_WEBHOOK_SECRET`, or the environment variable named by the source's
`webhook_secret_ref`. Deliveries are idempotent by delivery id.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import time
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from aegis_kb.api.deps import get_services
from aegis_kb.audit import AuditEvent, Event
from aegis_kb.domain import IdempotencyRecord, Source, SyncRun
from aegis_kb.errors import NotFound, Unauthenticated, ValidationFailed
from aegis_kb.services import Services

router = APIRouter(prefix="/hooks", tags=["webhooks"])
TOLERANCE_S = 300
_MAX_BODY = 64 * 1024


def _secret(svc: Services, source: Source) -> bytes | None:
    ref = source.config.get("webhook_secret_ref")
    if ref:
        value = os.environ.get(str(ref))
        return value.encode() if value else None
    s = svc.settings.webhook_secret
    return s.get_secret_value().encode() if s else None


def sign(secret: bytes, timestamp: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret, timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


@router.post("/kb/{product_id}/{source_id}", status_code=202)
async def kb_webhook(
    request: Request, product_id: uuid.UUID, source_id: uuid.UUID, svc: Services = Depends(get_services)
) -> JSONResponse:
    source = await svc.repo.get_source(product_id, source_id)
    secret = _secret(svc, source) if source else None
    if source is None or secret is None:
        raise NotFound(
            "webhook is not configured for this source"
        )  # same answer for "no source" and "no secret"
    body = await request.body()
    if len(body) > _MAX_BODY:
        raise ValidationFailed("webhook body too large")
    timestamp = request.headers.get("x-aegis-timestamp", "")
    delivery = request.headers.get("x-aegis-delivery", "")
    signature = request.headers.get("x-aegis-signature", "")
    try:
        fresh = abs(time.time() - int(timestamp)) <= TOLERANCE_S
    except ValueError:
        fresh = False
    if not (fresh and delivery and hmac.compare_digest(signature, sign(secret, timestamp, body))):
        raise Unauthenticated("invalid webhook signature")
    scope = f"webhook:{source_id}"
    request_sha = hashlib.sha256(body).hexdigest()
    first = await svc.repo.idempotency_put(
        IdempotencyRecord(
            scope=scope,
            key=delivery[:128],
            request_sha=request_sha,
            status_code=202,
            response={"queued": True},
        )
    )
    if not first:
        return JSONResponse({"queued": False, "duplicate": True}, status_code=200)
    run, created = await svc.repo.enqueue_run(
        SyncRun(product_id=product_id, source_id=source_id, trigger="webhook", requested_by="webhook")
    )
    svc.audit.emit(
        Event(
            AuditEvent.WEBHOOK_RECEIVED,
            product_id,
            "webhook",
            str(source_id),
            {"delivery": delivery[:128], "run_id": str(run.run_id), "coalesced": not created},
        )
    )
    return JSONResponse(
        {"queued": True, "run_id": str(run.run_id), "coalesced": not created}, status_code=202
    )
