"""Maintenance task for beat. The schedule itself is in `celery_app.BEAT_SCHEDULE`."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.celery_app import celery_app
from aegis_sdlc.core.config import Settings
from aegis_sdlc.repositories import nonces as nonces_repo
from aegis_sdlc.security.keys import Signer
from aegis_sdlc.tasks.runtime import run_task


async def purge_expired_nonces(factory: async_sessionmaker[AsyncSession], now: datetime | None = None) -> int:
    """Delete request nonces whose tokens have expired. Returns how many were removed."""
    async with factory() as session, session.begin():
        return await nonces_repo.purge_expired(session, now or datetime.now(UTC))


@celery_app.task(name="nonces.purge")
def purge_nonces() -> int:
    """Beat task (hourly): delete expired request nonces. Returns how many were removed."""

    async def work(factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer) -> int:
        return await purge_expired_nonces(factory)

    return asyncio.run(run_task(work))
