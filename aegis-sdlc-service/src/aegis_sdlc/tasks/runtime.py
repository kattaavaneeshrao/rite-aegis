"""What every task needs: settings, the signing key and a database session factory."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings, get_settings
from aegis_sdlc.core.database import create_engine, create_session_factory
from aegis_sdlc.security.keys import LocalKeySigner, Signer


async def run_task[T](
    work: Callable[[async_sessionmaker[AsyncSession], Settings, Signer], Awaitable[T]],
) -> T:
    """Run `work` with fresh resources and release them afterwards.

    Each Celery task runs in its own event loop (`asyncio.run`), and a database pool must not
    outlive its loop, so nothing is shared between tasks.
    """
    settings = get_settings()
    signer = LocalKeySigner.from_file(settings.signing_key_file, settings.signing_key_id, settings.app_env)
    engine = create_engine(settings)
    try:
        return await work(create_session_factory(engine), settings, signer)
    finally:
        await engine.dispose()
