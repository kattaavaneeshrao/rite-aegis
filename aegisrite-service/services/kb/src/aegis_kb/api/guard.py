"""Checks made before a request body is read (review S4-02).

FastAPI reads a request's body (a whole multipart upload, a whole JSON document) before it runs
the route's dependencies, the bearer-token check among them. Without this guard anyone who can
reach the service could make it store an upload of any size, or parse JSON of any size, with no
token at all. So, for every request that carries a body:

- a declared Content-Length over the route's limit is refused with 413 at once;
- the bearer token is verified first (except on webhooks, which carry their own signature, and
  when auth is disabled locally): 401 without reading a byte of the body;
- a body that grows past the limit while it streams (chunked, or a lying Content-Length) is cut
  off with 413.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from aegis_kb.api.auth import verify_token
from aegis_kb.config import Settings
from aegis_kb.errors import AegisError, PayloadTooLarge, Unauthenticated
from aegis_kb.observability import current_trace_id

_BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
WEBHOOK_PREFIX = "/hooks/"
WEBHOOK_MAX_BYTES = 64 * 1024  # as the webhook route checks it
UPLOAD_OVERHEAD = 1024 * 1024  # multipart boundaries and form fields around the file


def limit_for(path: str, method: str, settings: Settings) -> int:
    if path.startswith(WEBHOOK_PREFIX):
        return WEBHOOK_MAX_BYTES
    if method == "POST" and path.endswith("/knowledge/documents"):
        return settings.max_document_bytes + UPLOAD_OVERHEAD
    return settings.max_request_bytes


class RequestGuard:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] not in _BODY_METHODS:
            await self.app(scope, receive, send)
            return
        settings: Settings = scope["app"].state.services.settings
        path: str = scope["path"]
        limit = limit_for(path, scope["method"], settings)
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        declared = headers.get("content-length", "")
        if declared.isdigit() and int(declared) > limit:
            await _refuse(
                PayloadTooLarge(f"requests here are limited to {limit} bytes"), scope, receive, send
            )
            return
        if not path.startswith(WEBHOOK_PREFIX) and not settings.auth_disabled:
            scheme, _, token = headers.get("authorization", "").partition(" ")
            try:
                if scheme.lower() != "bearer" or not token.strip():
                    raise Unauthenticated("a bearer token is required")
                verify_token(token.strip(), settings)
            except AegisError as exc:
                await _refuse(exc, scope, receive, send)
                return

        received = 0

        async def limited() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise HTTPException(status_code=413, detail=f"requests here are limited to {limit} bytes")
            return message

        await self.app(scope, limited, send)


async def _refuse(exc: AegisError, scope: Scope, receive: Receive, send: Send) -> None:
    body: dict[str, Any] = {
        "type": f"https://aegis.rite.digital/problems/{exc.code}",
        "title": exc.title,
        "status": exc.status,
        "code": exc.code,
        "detail": exc.detail,
    }
    trace_id = current_trace_id()
    if trace_id:
        body["trace_id"] = trace_id
    response = JSONResponse(body, status_code=exc.status, media_type="application/problem+json")
    # The client may still be sending; close rather than wait to read what it sends.
    response.headers["connection"] = "close"
    await response(scope, receive, send)
