"""The daily retention purge (app.services.retention), as a Celery task. Celery calls it without an
event loop, so it runs the purge in one of its own, on its own connection."""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.celery_app import RETENTION_TASK, celery_app
from app.core.config import settings
from app.services import retention

logger = logging.getLogger(__name__)


async def _purge() -> dict[str, Any]:
    engine = create_async_engine(
        settings.database_url,
        poolclass=NullPool,
        connect_args=settings.database_connect_args,
    )
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        done = await retention.purge(factory, datetime.now(UTC))
    finally:
        await engine.dispose()
    return done.as_dict()


# Celery has no type hints.
@celery_app.task(  # type: ignore[untyped-decorator]
    name=RETENTION_TASK,
    autoretry_for=(Exception,),
    retry_backoff=60,
    max_retries=3,
)
def purge() -> dict[str, Any]:
    """Remove the Ask Aegis messages and audit blocks past their periods."""
    removed = asyncio.run(_purge())
    logger.info("Retention purge: %s", removed)
    return removed
