from __future__ import annotations

from pathlib import Path

from aegis_sdlc.celery_app import create_celery
from aegis_sdlc.core.config import Settings


def test_celery_is_json_only_acks_late_and_uses_the_configured_redis(tmp_path: Path) -> None:
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@db/aegis_sdlc",
        redis_url="redis://redis:6379/3",
        signing_key_file=tmp_path / "k.pem",
        app_env="test",
        aegis_base_url="http://aegis.test",
    )
    app = create_celery(settings)
    assert app.conf.broker_url == "redis://redis:6379/3"
    assert app.conf.result_backend == "redis://redis:6379/3"
    assert app.conf.task_acks_late is True
    assert app.conf.task_reject_on_worker_lost is True
    assert app.conf.task_serializer == "json"
    assert app.conf.result_serializer == "json"
    assert list(app.conf.accept_content) == ["json"]


def test_tasks_are_registered_and_scheduled(tmp_path: Path) -> None:
    from aegis_sdlc.celery_app import celery_app

    celery_app.loader.import_default_modules()
    for name in (
        "intake.check",
        "events.deliver",
        "events.sweep",
        "nonces.purge",
        "stages.run",
        "orchestrator.admit",
        "orchestrator.signal",
        "orchestrator.tick",
        "workspace.release",
    ):
        assert name in celery_app.tasks

    schedule = celery_app.conf.beat_schedule
    assert schedule["sweep-outbox"] == {"task": "events.sweep", "schedule": 30.0}
    assert schedule["tick"] == {"task": "orchestrator.tick", "schedule": 60.0}
    assert schedule["purge-nonces"] == {"task": "nonces.purge", "schedule": 3600.0}


def test_a_running_stage_task_is_never_handed_to_another_worker(tmp_path: Path) -> None:
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@db/aegis_sdlc",
        redis_url="redis://redis:6379/3",
        signing_key_file=tmp_path / "k.pem",
        app_env="test",
        aegis_base_url="http://aegis.test",
        stage_timeout_seconds=5400,
    )
    app = create_celery(settings)
    # the hard limit covers the longest task; Redis waits longer than that before it redelivers an unacknowledged one
    assert app.conf.task_time_limit > settings.run_allowance_seconds
    assert app.conf.task_soft_time_limit < app.conf.task_time_limit
    assert app.conf.broker_transport_options["visibility_timeout"] > app.conf.task_time_limit
