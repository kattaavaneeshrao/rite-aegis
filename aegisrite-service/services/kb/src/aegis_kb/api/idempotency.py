"""Idempotency-Key handling for commands (TRD 15.1): a retried request returns the stored response."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import Request

from aegis_kb.db.repo import MetadataRepo
from aegis_kb.domain import CallerContext, IdempotencyRecord
from aegis_kb.errors import IdempotencyKeyRequired, IdempotencyReuse, ValidationFailed

_MAX_KEY = 128
Handler = Callable[[], Awaitable[tuple[int, dict[str, Any]]]]


def idempotency_key(request: Request) -> str:
    key = request.headers.get("idempotency-key", "").strip()
    if not key:
        raise IdempotencyKeyRequired("send an Idempotency-Key header with this command")
    if len(key) > _MAX_KEY or not key.isprintable():
        raise ValidationFailed("Idempotency-Key must be printable and at most 128 characters")
    return key


def fingerprint(*parts: Any) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(p if isinstance(p, bytes) else json.dumps(p, sort_keys=True, default=str).encode())
        h.update(b"\x00")
    return h.hexdigest()


async def run_idempotent(
    request: Request,
    repo: MetadataRepo,
    caller: CallerContext,
    request_sha: str,
    handler: Handler,
) -> tuple[int, dict[str, Any], bool]:
    """Returns (status, body, replayed). The first request with a key runs `handler`; later ones with
    the same key and the same content get the stored response; the same key with different content
    is refused."""
    key = idempotency_key(request)
    scope = f"{caller.subject}:{request.method} {request.url.path}"
    prior = await repo.idempotency_get(scope, key)
    if prior is not None:
        if prior.request_sha != request_sha:
            raise IdempotencyReuse(f"Idempotency-Key {key!r} was used with a different request")
        return prior.status_code, prior.response or {}, True
    status, body = await handler()
    stored = await repo.idempotency_put(
        IdempotencyRecord(scope=scope, key=key, request_sha=request_sha, status_code=status, response=body)
    )
    if not stored:  # a concurrent request with the same key won the race: return its answer
        winner = await repo.idempotency_get(scope, key)
        if winner is not None:
            if winner.request_sha != request_sha:
                raise IdempotencyReuse(f"Idempotency-Key {key!r} was used with a different request")
            return winner.status_code, winner.response or {}, True
    return status, body, False
