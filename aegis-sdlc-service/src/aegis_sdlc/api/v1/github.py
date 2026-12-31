"""The GitHub webhook receiver. HTTP only: the mapping and the work are in `git.webhooks` and `git.sync`.

Order of checks, each failing closed: a secret is configured, the delivery carries a valid `X-Hub-Signature-256` over the raw
body (constant-time), the body is JSON, the repository is one a client registered, the installation (if known) matches, and
the delivery id is new. Only then is the work queued, and the answer is sent at once: GitHub gives a delivery a few seconds.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.api.deps import get_app_settings, get_dispatcher
from aegis_sdlc.api.envelope import APIResponse
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.database import get_session
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.integrations.code_hosts import webhooks
from aegis_sdlc.repositories import github as github_repo
from aegis_sdlc.tasks.dispatch import TaskDispatcher

router = APIRouter(prefix="/v1/github", tags=["github"])

MAX_BODY_BYTES = 2 * 1024 * 1024
_DELIVERY_ID = re.compile(r"[A-Za-z0-9-]{8,64}")
_EVENT = re.compile(r"[a-z_]{1,40}")

SettingsDep = Annotated[Settings, Depends(get_app_settings)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
DispatcherDep = Annotated[TaskDispatcher, Depends(get_dispatcher)]


@router.post("/webhook", response_model=APIResponse[dict[str, str]])
async def receive(
    request: Request,
    settings: SettingsDep,
    session: SessionDep,
    dispatcher: DispatcherDep,
    x_github_event: Annotated[str | None, Header()] = None,
    x_github_delivery: Annotated[str | None, Header()] = None,
    x_hub_signature_256: Annotated[str | None, Header()] = None,
) -> APIResponse[dict[str, str]]:
    """Receive a GitHub delivery: verify it, record its id, queue the work."""
    secret = settings.github_webhook_secret
    if secret is None:
        raise AppError(status_code=404, code="webhook_not_configured", message="Webhooks are not configured")
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise AppError(status_code=413, code="body_too_large", message="The body is too large")
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise AppError(status_code=413, code="body_too_large", message="The body is too large")
    if not webhooks.verify_signature(secret.get_secret_value().encode(), body, x_hub_signature_256):
        raise AppError(status_code=401, code="unauthorized", message="Authentication failed")
    if x_github_event is None or not _EVENT.fullmatch(x_github_event):
        raise AppError(status_code=400, code="bad_event", message="Missing or invalid X-GitHub-Event")
    if x_github_delivery is None or not _DELIVERY_ID.fullmatch(x_github_delivery):
        raise AppError(status_code=400, code="bad_delivery", message="Missing or invalid X-GitHub-Delivery")
    if x_github_event == "ping":
        return APIResponse(success=True, data={"status": "pong"})
    payload = _json_object(body)
    repository = webhooks.repository_of(payload)
    if repository is None:
        raise AppError(status_code=400, code="bad_payload", message="The delivery names no repository")
    known = await github_repo.allowed_repositories(session, repository)
    if not known:
        raise AppError(status_code=403, code="repository_not_allowed", message="Unknown repository")
    installation = webhooks.installation_of(payload)
    if installation is not None and all(
        r.installation_id is not None and r.installation_id != installation for r in known
    ):
        raise AppError(status_code=403, code="repository_not_allowed", message="Unknown repository")
    fresh = await github_repo.record_delivery(session, x_github_delivery, x_github_event, repository)
    await session.commit()
    if not fresh:
        return APIResponse(success=True, data={"status": "duplicate"})
    if webhooks.parse_hook(x_github_event, payload) is None:
        return APIResponse(success=True, data={"status": "ignored"})
    dispatcher.enqueue_github_event(x_github_delivery, x_github_event, body.decode("utf-8"))
    return APIResponse(success=True, data={"status": "accepted"})


def _json_object(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise AppError(status_code=400, code="bad_payload", message="The body is not JSON") from None
    if not isinstance(payload, dict):
        raise AppError(status_code=400, code="bad_payload", message="The body is not a JSON object")
    return payload
