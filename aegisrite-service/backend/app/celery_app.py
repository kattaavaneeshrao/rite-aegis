"""Celery: Aegis's daily housekeeping (the user's call, 21 Oct), on the same Redis as sign-in
sessions (settings.redis_url).

    celery -A app.celery_app worker      # runs the tasks (container celery-worker)
    celery -A app.celery_app beat        # starts them on schedule (container celery-beat)

It runs four tasks: the retention purge, every day at 01:30 UTC (app.tasks.retention), and the
notifications poller, every 15 seconds (app.tasks.notifications), which tells the System Map's
Teams and Email boxes about incidents and approvals, and, every minute, the push of approved fix
records to the knowledge base that did not get through (app.tasks.fix_records), and, every 30
seconds, the approved code fixes the SDLC Service has not taken yet (app.tasks.sdlc). Incidents,
approvals and the agents' schedules stay on Core (Temporal).
"""

from celery import Celery
from celery.schedules import crontab

from app.core.config import settings

RETENTION_TASK = "aegis.retention.purge"
NOTIFICATIONS_TASK = "aegis.notifications.poll"
FIX_RECORDS_TASK = "aegis.fix_records.push"
SDLC_SUBMIT_TASK = "aegis.sdlc.submit"

celery_app = Celery(
    "aegis",
    broker=settings.redis_url,
    include=[
        "app.tasks.retention",
        "app.tasks.notifications",
        "app.tasks.fix_records",
        "app.tasks.sdlc",
    ],
)
celery_app.conf.update(
    timezone="UTC",
    enable_utc=True,
    # A task a worker dies in is run again: the purge is safe to repeat.
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_ignore_result=True,
    broker_connection_retry_on_startup=True,
    broker_use_ssl=settings.redis_ssl_args or None,
    beat_schedule={
        "retention-purge": {"task": RETENTION_TASK, "schedule": crontab(hour=1, minute=30)},
        # A poll still queued when the next one is due is dropped: the next one does its work.
        "notifications-poll": {
            "task": NOTIFICATIONS_TASK,
            "schedule": 15.0,
            "options": {"expires": 14},
        },
        # Approved fix records the knowledge base has not taken yet (Aegis v2 B6): each waits
        # its own doubling delay, so a tick with nothing due does nothing.
        "fix-records-push": {
            "task": FIX_RECORDS_TASK,
            "schedule": 60.0,
            "options": {"expires": 55},
        },
        # Approved code fixes the SDLC Service has not taken yet (Aegis v2 Phase 6): each waits its
        # own doubling delay, so a tick with nothing due does nothing.
        "sdlc-submit": {
            "task": SDLC_SUBMIT_TASK,
            "schedule": 30.0,
            "options": {"expires": 25},
        },
    },
)
