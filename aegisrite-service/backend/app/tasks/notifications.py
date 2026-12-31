"""The notifications poller (app.notifications.poller), as a Celery task. Celery beat starts it
every 15 seconds; like the retention purge it runs in an event loop of its own, on its own
connection."""

import asyncio
import logging
from typing import Any

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.celery_app import NOTIFICATIONS_TASK, celery_app
from app.core.config import settings
from app.notifications.poller import Notifier

logger = logging.getLogger(__name__)


async def _poll() -> dict[str, int]:
    engine = create_async_engine(
        settings.database_url,
        poolclass=NullPool,
        connect_args=settings.database_connect_args,
    )
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        done = await Notifier(factory).run_pass()
    finally:
        await engine.dispose()
    return done.as_dict()


# Celery has no type hints. No autoretry: the next tick is the retry.
@celery_app.task(name=NOTIFICATIONS_TASK)  # type: ignore[untyped-decorator]
def poll() -> dict[str, Any]:
    """Tell the Teams and Email boxes of the saved maps about new incident events."""
    done = asyncio.run(_poll())
    if any(done.values()):
        logger.info("Notifications: %s", done)
    return done
