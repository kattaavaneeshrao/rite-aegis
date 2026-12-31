"""GitHub tasks: handle a webhook delivery (GitHub, or another host), poll pull requests (beat), purge old delivery ids (beat)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

from celery import Task
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.celery_app import celery_app
from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts import host_webhooks, webhooks
from aegis_sdlc.integrations.code_hosts.github_api import (
    GitHubApi,
    GitHubError,
    GitHubRateLimited,
    credentials_from_settings,
)
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import CodeHosts, other_hosts_configured
from aegis_sdlc.integrations.code_hosts.sync import handle_hook, poll_pull_requests
from aegis_sdlc.repositories import github as github_repo
from aegis_sdlc.security.keys import Signer
from aegis_sdlc.tasks.dispatch import CeleryDispatcher
from aegis_sdlc.tasks.runtime import run_task

logger = logging.getLogger(__name__)

DELIVERY_RETENTION = timedelta(days=7)
_MAX_RETRIES = 5


@celery_app.task(name="github.event", bind=True, max_retries=_MAX_RETRIES)
def github_event(
    self: Task[[str, str, str], list[str]], delivery_id: str, event: str, payload_json: str
) -> list[str]:
    """Handle one verified webhook delivery. A rate limit or a GitHub outage retries the task with a delay."""

    async def work(
        factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer
    ) -> list[str]:
        if not settings.github_configured:
            return ["not_configured"]
        hook = webhooks.parse_hook(event, json.loads(payload_json))
        if hook is None:
            return ["ignored"]
        api = GitHubApi(settings, credentials_from_settings(settings))
        try:
            return await handle_hook(factory, api, hook, settings=settings, dispatcher=CeleryDispatcher())
        finally:
            await api.aclose()

    try:
        return asyncio.run(run_task(work))
    except GitHubRateLimited as exc:
        raise self.retry(countdown=min(int(exc.retry_after) + 1, 900), exc=exc) from exc
    except GitHubError as exc:
        if exc.status == 0 or exc.status >= 500:
            raise self.retry(countdown=30 * (self.request.retries + 1), exc=exc) from exc
        logger.error(
            "github delivery dropped",
            extra={"context": {"delivery": delivery_id, "event": event, "status": exc.status}},
        )
        return ["dropped"]
    except PublishRefused as exc:
        logger.error(
            "github delivery refused", extra={"context": {"delivery": delivery_id, "reason": exc.reason}}
        )
        return ["dropped"]


@celery_app.task(name="github.host_event", bind=True, max_retries=_MAX_RETRIES)
def host_event(
    self: Task[[str, str, str, str], list[str]],
    provider: str,
    delivery_id: str,
    event: str,
    payload_json: str,
) -> list[str]:
    """Handle one verified GitLab, Bitbucket or Azure DevOps delivery. A rate limit or an outage retries with a delay."""

    async def work(
        factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer
    ) -> list[str]:
        if not settings.webhook_configured(provider):
            return ["not_configured"]
        hook = host_webhooks.parse_hook(provider, event, json.loads(payload_json))
        if hook is None:
            return ["ignored"]
        hosts = CodeHosts.from_settings(settings)
        try:
            return await handle_hook(factory, hosts, hook, settings=settings, dispatcher=CeleryDispatcher())
        finally:
            await hosts.aclose()

    try:
        return asyncio.run(run_task(work))
    except GitHubRateLimited as exc:
        raise self.retry(countdown=min(int(exc.retry_after) + 1, 900), exc=exc) from exc
    except GitHubError as exc:
        if exc.status == 0 or exc.status >= 500:
            raise self.retry(countdown=30 * (self.request.retries + 1), exc=exc) from exc
        logger.error(
            "host delivery dropped",
            extra={
                "context": {
                    "provider": provider,
                    "delivery": delivery_id,
                    "event": event,
                    "status": exc.status,
                }
            },
        )
        return ["dropped"]
    except PublishRefused as exc:
        logger.error(
            "host delivery refused",
            extra={"context": {"provider": provider, "delivery": delivery_id, "reason": exc.reason}},
        )
        return ["dropped"]


@celery_app.task(name="github.poll")
def github_poll() -> int:
    """Beat task (every minute): read the pull requests that are due. Returns how many it read."""

    async def work(factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer) -> int:
        if not settings.github_configured and not other_hosts_configured(settings):
            return 0
        hosts = CodeHosts.from_settings(settings)
        try:
            result = await poll_pull_requests(
                factory, hosts, settings=settings, dispatcher=CeleryDispatcher()
            )
        finally:
            await hosts.aclose()
        return result.checked

    return asyncio.run(run_task(work))


async def purge_deliveries(factory: async_sessionmaker[AsyncSession], now: datetime | None = None) -> int:
    """Delete webhook delivery ids older than a week. Returns how many were removed."""
    async with factory() as session, session.begin():
        return await github_repo.purge_deliveries(session, (now or datetime.now(UTC)) - DELIVERY_RETENTION)


@celery_app.task(name="github.purge")
def github_purge() -> int:
    """Beat task (daily): delete old webhook delivery ids."""

    async def work(factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer) -> int:
        return await purge_deliveries(factory)

    return asyncio.run(run_task(work))
