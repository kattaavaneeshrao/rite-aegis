"""The webhook receivers of GitLab, Bitbucket Cloud and Azure DevOps. HTTP only: the mapping is in `git.host_webhooks`, the work in
`git.sync`. The GitHub receiver (`routes.github`) works the same way.

Order of checks, each failing closed: the host's secret is configured (else 404), the body is not too large, the delivery is
authentic (GitLab `X-Gitlab-Token`, Bitbucket `X-Hub-Signature` over the raw body, Azure DevOps basic auth; all constant-time),
the body is a JSON object, the repository is one a client registered, and the delivery id is new. Only then is the work queued, and
the answer is sent at once.

An unknown repository, an event the service does nothing for and a duplicate are answered with 200 (`ignored`, `duplicate`),
not an error: GitLab and Azure DevOps switch a hook off after repeated failures, and one webhook can cover more repositories
than the service watches.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.api.deps import get_app_settings, get_dispatcher
from aegis_sdlc.api.envelope import APIResponse
from aegis_sdlc.api.v1.github import MAX_BODY_BYTES
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.database import get_session
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.integrations.code_hosts import host_webhooks as hooks
from aegis_sdlc.repositories import github as github_repo
from aegis_sdlc.tasks.dispatch import TaskDispatcher

router = APIRouter(prefix="/v1/webhooks", tags=["webhooks"])

SettingsDep = Annotated[Settings, Depends(get_app_settings)]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
DispatcherDep = Annotated[TaskDispatcher, Depends(get_dispatcher)]
Response = APIResponse[dict[str, str]]


def _refuse(status: int, code: str, message: str) -> AppError:
    return AppError(status_code=status, code=code, message=message)


def _unauthorized() -> AppError:
    return _refuse(401, "unauthorized", "Authentication failed")


async def _body(request: Request) -> bytes:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise _refuse(413, "body_too_large", "The body is too large")
    body = await request.body()
    if len(body) > MAX_BODY_BYTES:
        raise _refuse(413, "body_too_large", "The body is too large")
    return body


def _json_object(body: bytes) -> dict[str, Any]:
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        raise _refuse(400, "bad_payload", "The body is not JSON") from None
    if not isinstance(payload, dict):
        raise _refuse(400, "bad_payload", "The body is not a JSON object")
    return payload


async def _accept(
    provider: str,
    event: str,
    delivery_header: str | None,
    body: bytes,
    session: AsyncSession,
    dispatcher: TaskDispatcher,
) -> Response:
    """The checks after authentication: repository, deduplication, mapping, queueing."""
    payload = _json_object(body)
    repository = hooks.repository_of(provider, payload)
    if repository is None:
        return APIResponse(success=True, data={"status": "ignored"})
    if not await github_repo.allowed_repositories(session, repository, provider):
        return APIResponse(success=True, data={"status": "ignored"})
    if hooks.parse_hook(provider, event, payload) is None:
        return APIResponse(success=True, data={"status": "ignored"})
    delivery = hooks.delivery_id(provider, delivery_header, body)
    fresh = await github_repo.record_delivery(session, delivery, event[:80], repository, provider)
    await session.commit()
    if not fresh:
        return APIResponse(success=True, data={"status": "duplicate"})
    dispatcher.enqueue_host_event(provider, delivery, event, body.decode("utf-8"))
    return APIResponse(success=True, data={"status": "accepted"})


@router.post("/gitlab", response_model=Response)
async def receive_gitlab(
    request: Request,
    settings: SettingsDep,
    session: SessionDep,
    dispatcher: DispatcherDep,
    x_gitlab_token: Annotated[str | None, Header()] = None,
    x_gitlab_event: Annotated[str | None, Header()] = None,
    x_gitlab_event_uuid: Annotated[str | None, Header()] = None,
) -> Response:
    """Receive a GitLab webhook (merge request, pipeline and note events)."""
    secret = settings.gitlab_webhook_secret
    if secret is None:
        raise _refuse(404, "webhook_not_configured", "Webhooks are not configured")
    body = await _body(request)
    if not hooks.verify_gitlab(secret.get_secret_value(), x_gitlab_token):
        raise _unauthorized()
    return await _accept(hooks.GITLAB, x_gitlab_event or "", x_gitlab_event_uuid, body, session, dispatcher)


@router.post("/bitbucket", response_model=Response)
async def receive_bitbucket(
    request: Request,
    settings: SettingsDep,
    session: SessionDep,
    dispatcher: DispatcherDep,
    x_hub_signature: Annotated[str | None, Header()] = None,
    x_event_key: Annotated[str | None, Header()] = None,
    x_request_uuid: Annotated[str | None, Header()] = None,
) -> Response:
    """Receive a Bitbucket Cloud webhook (pull request and commit status events)."""
    secret = settings.bitbucket_webhook_secret
    if secret is None:
        raise _refuse(404, "webhook_not_configured", "Webhooks are not configured")
    body = await _body(request)
    if not hooks.verify_bitbucket(secret.get_secret_value().encode(), body, x_hub_signature):
        raise _unauthorized()
    return await _accept(hooks.BITBUCKET, x_event_key or "", x_request_uuid, body, session, dispatcher)


@router.post("/azure", response_model=Response)
async def receive_azure(
    request: Request,
    settings: SettingsDep,
    session: SessionDep,
    dispatcher: DispatcherDep,
    authorization: Annotated[str | None, Header()] = None,
) -> Response:
    """Receive an Azure DevOps service hook (pull request, comment and build events)."""
    user, password = settings.azure_webhook_user, settings.azure_webhook_password
    if user is None or password is None:
        raise _refuse(404, "webhook_not_configured", "Webhooks are not configured")
    body = await _body(request)
    if not hooks.verify_azure(user, password.get_secret_value(), authorization):
        raise _unauthorized()
    payload = _json_object(body)
    notification = payload.get("id")
    return await _accept(
        hooks.AZURE,
        str(payload.get("eventType", "")),
        notification if isinstance(notification, str) else None,
        body,
        session,
        dispatcher,
    )
