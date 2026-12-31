"""Oversight's and Audit's registration in the worker (Aegis v2 B7): the workflows and activities
on `aegis.system`, the every-minute and weekly schedules, and the workflows running through Core.

The first test needs nothing; the rest run only when AEGIS_WORKFLOW_TESTS=1 (a Temporal dev
server, in a Linux container) and the review runs need PostgreSQL as well.
"""

import asyncio
import inspect
import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity
from temporalio.client import Client, Schedule, ScheduleActionStartWorkflow, ScheduleOverlapPolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app import worker as worker_module
from app.ai.models import stand_in
from app.api.v1 import audit as audit_api
from app.core import core_client
from app.core.config import settings
from app.core.core_client import SYSTEM_TASK_QUEUE
from app.models.audit_review import AuditReport
from app.models.oversight import OversightReview
from app.oversight.audit_review import REVIEW_TASK as AUDIT_TASK
from app.oversight.audit_review import AuditReviewActivities
from app.oversight.review import OversightActivities
from app.oversight.types import AuditReviewRequest, ReviewTick
from app.workflows.audit_review import (
    AUDIT_REVIEW_RUN_ID,
    AUDIT_REVIEW_SCHEDULE_ID,
    AuditReviewWorkflow,
)
from app.workflows.heartbeat import HEARTBEAT_AGENTS
from app.workflows.oversight_review import (
    OVERSIGHT_REVIEW_SCHEDULE_ID,
    REVIEW_EVERY,
    OversightReviewWorkflow,
)
from tests.oversight_helpers import (
    NOW,
    Judge,
    add_detection,
    close_incident,
    judge_gateway,
    make_incident,
    minutes_ago,
)

workflow_tests = pytest.mark.skipif(
    os.environ.get("AEGIS_WORKFLOW_TESTS") != "1",
    reason="Set AEGIS_WORKFLOW_TESTS=1 to run workflow tests against Core's dev server",
)


def names(fns: list[Any]) -> set[str]:
    return {str(activity._Definition.must_from_callable(fn).name) for fn in fns}


def test_the_system_worker_runs_both_workflows_and_their_activities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[dict[str, Any]] = []

    class Recorder:
        def __init__(self, client: object, **config: Any) -> None:
            made.append(config)

    monkeypatch.setattr(worker_module, "Worker", Recorder)
    workers = worker_module.build_workers(object(), [])  # type: ignore[arg-type]
    assert len(workers) == 1
    (system,) = made
    assert system["task_queue"] == SYSTEM_TASK_QUEUE == "aegis.system"
    assert {OversightReviewWorkflow, AuditReviewWorkflow} <= set(system["workflows"])
    assert {"review_oversight_queue", "run_audit_review"} <= names(system["activities"])
    # The hourly chain check beside them is still registered.
    assert "verify_audit_chain" in names(system["activities"])


def test_the_worker_creates_both_schedules_when_it_starts() -> None:
    source = inspect.getsource(worker_module.run)
    assert "ensure_oversight_review_schedule(client)" in source
    assert "ensure_audit_review_schedule(client)" in source
    assert "oversight" in HEARTBEAT_AGENTS


def test_the_schedule_ids_and_cadence() -> None:
    assert (
        OVERSIGHT_REVIEW_SCHEDULE_ID == "oversight-review" and timedelta(seconds=60) == REVIEW_EVERY
    )
    assert AUDIT_REVIEW_SCHEDULE_ID == "audit-review" and AUDIT_REVIEW_RUN_ID == "audit-review-run"
    assert worker_module.AUDIT_TIME_ZONE == "Asia/Kolkata"
    assert settings.audit_review_cron == "0 6 * * 1"
    assert settings.oversight_reviews_per_hour == 120


@pytest.fixture
async def env() -> AsyncGenerator[WorkflowEnvironment, None]:
    environment = await WorkflowEnvironment.start_local()
    try:
        yield environment
    finally:
        await environment.shutdown()


async def describe(client: Client, schedule_id: str) -> Any:
    return await client.get_schedule_handle(schedule_id).describe()


def calendar(schedule: Schedule) -> tuple[int, int, int]:
    """(minute, hour, weekday) of the one calendar entry Core keeps for a cron expression (it
    describes a cron as calendars, not as the text it was given)."""
    (entry,) = schedule.spec.calendars
    (minute,), (hour,), (weekday,) = entry.minute, entry.hour, entry.day_of_week
    assert minute.start == minute.end and hour.start == hour.end and weekday.start == weekday.end
    return minute.start, hour.start, weekday.start


@workflow_tests
async def test_the_review_schedules_are_created_once_with_their_specs(
    env: WorkflowEnvironment,
) -> None:
    for _ in range(2):  # a second start of the worker finds them and keeps them
        await worker_module.ensure_oversight_review_schedule(env.client)
        await worker_module.ensure_audit_review_schedule(env.client)

    oversight = (await describe(env.client, "oversight-review")).schedule
    assert [i.every for i in oversight.spec.intervals] == [timedelta(seconds=60)]
    assert isinstance(oversight.action, ScheduleActionStartWorkflow)
    assert oversight.action.workflow == "OversightReviewWorkflow"
    assert oversight.action.task_queue == "aegis.system"
    assert oversight.policy.overlap == ScheduleOverlapPolicy.SKIP

    audit = (await describe(env.client, "audit-review")).schedule
    assert calendar(audit) == (0, 6, 1)  # Monday 06:00 ...
    assert audit.spec.time_zone_name == "Asia/Kolkata"
    assert isinstance(audit.action, ScheduleActionStartWorkflow)
    assert audit.action.workflow == "AuditReviewWorkflow"
    assert audit.action.task_queue == "aegis.system"
    assert audit.policy.overlap == ScheduleOverlapPolicy.SKIP
    listed = [s.id async for s in await env.client.list_schedules()]
    assert listed.count("oversight-review") == listed.count("audit-review") == 1


@workflow_tests
async def test_a_changed_audit_cron_is_used_for_a_new_schedule(
    env: WorkflowEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "audit_review_cron", "30 5 * * 2")
    await worker_module.ensure_audit_review_schedule(env.client)
    schedule: Schedule = (await describe(env.client, "audit-review")).schedule
    assert calendar(schedule) == (30, 5, 2)


@workflow_tests
async def test_the_oversight_workflow_runs_one_review_pass_through_its_activity(
    env: WorkflowEnvironment, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await add_detection(session_factory, at=datetime.now(UTC) - timedelta(minutes=5))
    activities = OversightActivities(session_factory, llm=judge_gateway(Judge()))
    async with Worker(
        env.client,
        task_queue=SYSTEM_TASK_QUEUE,
        workflows=[OversightReviewWorkflow],
        activities=[activities.review_oversight_queue],
    ):
        tick = await env.client.execute_workflow(
            OversightReviewWorkflow.run,
            id=f"oversight-review-test-{uuid.uuid4().hex[:6]}",
            task_queue=SYSTEM_TASK_QUEUE,
        )
    assert isinstance(tick, ReviewTick)
    assert (tick.reviewed, tick.backlog, tick.status) == (1, 0, "reviewed")
    async with session_factory() as session:
        assert len(list(await session.scalars(select(OversightReview)))) == 1


@workflow_tests
async def test_the_audit_workflow_writes_a_report_and_a_second_start_is_refused_while_it_runs(
    env: WorkflowEnvironment,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident = await make_incident(session_factory, entity="TABLE_A")
    await close_incident(session_factory, incident, at=minutes_ago(30))
    activities = AuditReviewActivities(
        session_factory,
        llm=stand_in({AUDIT_TASK: lambda request: {"summary": "Fine.", "findings": []}}),
        now=lambda: NOW,
    )
    async with Worker(
        env.client,
        task_queue=SYSTEM_TASK_QUEUE,
        workflows=[AuditReviewWorkflow],
        activities=[activities.run_audit_review],
    ):
        report_id = await env.client.execute_workflow(
            AuditReviewWorkflow.run,
            AuditReviewRequest(requested_by="admin@rite.digital", reason="Test"),
            id="audit-review-test",
            task_queue=SYSTEM_TASK_QUEUE,
        )
    async with session_factory() as session:
        report = await session.get(AuditReport, uuid.UUID(report_id))
    assert report is not None and report.sample_size == 1 and report.trigger == "manual"

    # The API's starter, against this Core: the first start runs (no worker takes it here, so it
    # stays running), the second finds it still running.
    async def connected() -> Client:
        return env.client

    monkeypatch.setattr(core_client, "get_core_client", connected)
    request = AuditReviewRequest(requested_by="admin@rite.digital", reason="Again")
    assert await audit_api._start_review(AUDIT_REVIEW_RUN_ID, request) is True
    assert await audit_api._start_review(AUDIT_REVIEW_RUN_ID, request) is False
    with pytest.raises(WorkflowAlreadyStartedError):
        await env.client.start_workflow(
            AuditReviewWorkflow.run, request, id=AUDIT_REVIEW_RUN_ID, task_queue=SYSTEM_TASK_QUEUE
        )
    await env.client.get_workflow_handle(AUDIT_REVIEW_RUN_ID).terminate()


@workflow_tests
async def test_a_triggered_schedule_starts_an_oversight_pass(
    env: WorkflowEnvironment, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    """The schedule's own action runs the workflow on aegis.system with the activity registered."""
    await add_detection(session_factory, at=datetime.now(UTC) - timedelta(minutes=5))
    activities = OversightActivities(session_factory, llm=judge_gateway(Judge()))
    await worker_module.ensure_oversight_review_schedule(env.client)
    async with Worker(
        env.client,
        task_queue=SYSTEM_TASK_QUEUE,
        workflows=[OversightReviewWorkflow],
        activities=[activities.review_oversight_queue],
    ):
        await env.client.get_schedule_handle("oversight-review").trigger()
        for _ in range(100):
            async with session_factory() as session:
                found = list(await session.scalars(select(OversightReview)))
            if found:
                break
            await asyncio.sleep(0.2)
    assert len(found) == 1
