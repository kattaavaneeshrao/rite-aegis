"""Pushing approved fix records to the knowledge base again (Aegis v2 B6), as a Celery task. Celery
beat starts it every minute; like the other tasks it runs in an event loop of its own, on its own
connection. A record the knowledge base refused or could not be reached for waits a doubling delay
(app.verify.service.retry_delay) before it is tried again."""

import asyncio
import logging
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.celery_app import FIX_RECORDS_TASK, celery_app
from app.core.config import settings
from app.verify.service import retry_unpushed

logger = logging.getLogger(__name__)


async def _push() -> dict[str, int]:
    engine = create_async_engine(
        settings.database_url,
        poolclass=NullPool,
        connect_args=settings.database_connect_args,
    )
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        return await retry_unpushed(factory)
    finally:
        await engine.dispose()


# Celery has no type hints. No autoretry: the next tick is the retry.
@celery_app.task(name=FIX_RECORDS_TASK)  # type: ignore[untyped-decorator]
def push() -> dict[str, Any]:
    """Push the approved fix records the knowledge base has not taken yet."""
    done = asyncio.run(_push())
    if done["tried"]:
        logger.info("Fix records: %s", done)
    return dict(done)
