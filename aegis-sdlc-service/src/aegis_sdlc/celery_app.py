"""Celery app. Each state change is one short task; state lives in PostgreSQL, not in the broker.

Start a worker with `aegis-sdlc worker` (or `celery -A aegis_sdlc.celery_app:celery_app worker`).
"""

from __future__ import annotations

from typing import Any

from celery import Celery
from celery.signals import setup_logging

from aegis_sdlc.core.config import Settings, get_settings
from aegis_sdlc.core.logs import configure_logging

# Modules that define tasks; the worker imports them at start-up.
TASK_MODULES = [
    "aegis_sdlc.tasks.intake",
    "aegis_sdlc.tasks.orchestrator",
    "aegis_sdlc.tasks.events",
    "aegis_sdlc.tasks.schedule",
    "aegis_sdlc.tasks.workspace",
    "aegis_sdlc.tasks.github",
]

BEAT_SCHEDULE = {
    "sweep-outbox": {"task": "events.sweep", "schedule": 30.0},
    "tick": {"task": "orchestrator.tick", "schedule": 60.0},
    "purge-nonces": {"task": "nonces.purge", "schedule": 3600.0},
    # CI, merge and close for pull requests: the safety net under webhooks, the only source without them
    "github-poll": {"task": "github.poll", "schedule": 60.0},
    "github-purge": {"task": "github.purge", "schedule": 86400.0},
}


def create_celery(settings: Settings) -> Celery:
    """Build a Celery app on the configured Redis."""
    redis_url = settings.redis_url.get_secret_value()
    app = Celery("aegis_sdlc", broker=redis_url, backend=redis_url, include=TASK_MODULES)
    # the longest task is a stage run (`run_allowance_seconds`); Redis gives an unacknowledged task to another worker
    # after the visibility timeout, so it must be longer than that, or a task still running would be sent twice
    hard_limit = settings.run_allowance_seconds + 300
    visibility = hard_limit + 600
    app.conf.update(
        # a task is acknowledged after it finishes, and goes back to the queue if its worker dies
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        # json only: a pickled message from the broker would run code in the worker
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        broker_connection_retry_on_startup=True,
        worker_prefetch_multiplier=1,
        beat_schedule=BEAT_SCHEDULE,
        task_time_limit=hard_limit,
        task_soft_time_limit=hard_limit - 60,
        broker_transport_options={"visibility_timeout": visibility},
        result_backend_transport_options={"visibility_timeout": visibility},
    )
    return app


@setup_logging.connect
def _logging(**_: Any) -> None:
    """The workers log as the API does (JSON lines with context), instead of Celery's own setup."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_format)


celery_app = create_celery(get_settings())
