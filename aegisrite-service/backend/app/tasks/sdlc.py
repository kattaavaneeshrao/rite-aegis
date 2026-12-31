"""Sending approved code fixes to the SDLC Service again (Aegis v2 Phase 6), as a Celery task.
Celery beat starts it every 30 seconds; like the other tasks it runs in an event loop of its own,
on its own connection. A work item that could not be delivered waits a doubling delay
(app.sdlc.submit.retry_delay), so a tick with nothing due does nothing."""

import asyncio
import logging

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.celery_app import SDLC_SUBMIT_TASK, celery_app
from app.core.config import settings
from app.sdlc.client import SdlcClient
from app.sdlc.submit import Submitter

logger = logging.getLogger(__name__)


async def _submit() -> dict[str, int]:
    client = SdlcClient.from_settings()
    if not client.configured:
        return {}
    engine = create_async_engine(
        settings.database_url,
        poolclass=NullPool,
        connect_args=settings.database_connect_args,
    )
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        return await Submitter(factory, client).sweep()
    finally:
        await engine.dispose()


# Celery has no type hints. No autoretry: the next tick is the retry.
@celery_app.task(name=SDLC_SUBMIT_TASK)  # type: ignore[untyped-decorator]
def submit() -> dict[str, int]:
    """Send the code fixes whose time to be sent (again) has come."""
    done = asyncio.run(_submit())
    if any(done.values()):
        logger.info("SDLC submissions: %s", done)
    return done
