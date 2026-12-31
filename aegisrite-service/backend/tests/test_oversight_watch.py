"""Oversight's watch after a resolved fix (SDLC v5), through OversightWatchWorkflow in Core's
time-skipping test server, with the real watch activities on PostgreSQL.

The SDLC ledger and the knowledge base are transports that record what they are sent; the signal
that lets the incident's own workflow end is a recording stand-in. Covered: a green watch closes the
incident, writes the knowledge entry and tells the ledger (and survives a ledger outage); a
recurrence reopens the incident for a person's approval and tells the ledger `reopened`, without a
knowledge entry; a recurrence after an earlier reopen is flagged for a person; the settings shorten
the watch; and a `resolved` event begins the watch with the timing in force.

Runs only when AEGIS_WORKFLOW_TESTS=1 (set in CI) and TEST_DATABASE_URL is set.
"""

import json
import os
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from app.core.config import Settings, settings
from app.knowledge.admin import KnowledgeAdmin
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.sdlc import SdlcWatch, SdlcWorkItem
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.sdlc import watch as watching
from app.sdlc.client import SdlcClient
from app.sdlc.proxy import watch_read
from app.sdlc.types import WatchEnd, WatchRequest
from app.sdlc.watch_activities import WatchActivities
from app.workflows.oversight_watch import OversightWatchWorkflow
from app.workflows.types import CloseRequest
from tests.mock_product import make_signer
from tests.sdlc_s7_helpers import Fix, approved_fix

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("AEGIS_WORKFLOW_TESTS") != "1",
        reason="Set AEGIS_WORKFLOW_TESTS=1 to run workflow tests against Core's test server",
    ),
    pytest.mark.usefixtures("seeded_catalog"),
]

Factory = async_sessionmaker[AsyncSession]
QUEUE = "aegis.system"
DAY = 86_400
PR_URL = "https://github.com/rite/ritesync/pull/42"


@dataclass
class Outside:
    """The SDLC ledger, the knowledge base and the incident workflow's signal, as stand-ins."""

    ledger: list[dict[str, Any]] = field(default_factory=list)
    ledger_paths: list[str] = field(default_factory=list)
    ledger_down: int = 0
    ledger_refuses: bool = False
    knowledge: list[dict[str, Any]] = field(default_factory=list)
    closed: list[tuple[str, CloseRequest]] = field(default_factory=list)

    def sdlc_handler(self, request: httpx.Request) -> httpx.Response:
        if self.ledger_down:
            self.ledger_down -= 1
            return httpx.Response(503, json={"error": {"code": "down", "message": "down"}})
        if self.ledger_refuses:
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "none"}})
        self.ledger_paths.append(request.url.path)
        self.ledger.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"recorded": True}})

    def kb_handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.knowledge.extend(body["records"])
        return httpx.Response(
            200, json={"results": [{"outcome": "indexed"} for _ in body["records"]]}
        )

    async def closer(self, workflow_id: str, request: CloseRequest) -> None:
        self.closed.append((workflow_id, request))


@pytest.fixture
def outside() -> Outside:
    return Outside()


@pytest.fixture
async def env() -> AsyncGenerator[WorkflowEnvironment, None]:
    environment = await WorkflowEnvironment.start_time_skipping()
    try:
        yield environment
    finally:
        await environment.shutdown()


def activities(session_factory: Factory, outside: Outside) -> WatchActivities:
    def client() -> SdlcClient:
        return SdlcClient(
            base_url="http://sdlc.test",
            client_id="aegis",
            service_id="aegis-sdlc",
            timeout=5.0,
            signer=lambda: make_signer("aegis-watch-test"),
            transport=httpx.MockTransport(outside.sdlc_handler),
        )

    return WatchActivities(
        session_factory,
        client_factory=client,
        knowledge=KnowledgeAdmin(transport=httpx.MockTransport(outside.kb_handler)),
        incident_closer=outside.closer,
    )


async def run_watch(
    env: WorkflowEnvironment,
    session_factory: Factory,
    outside: Outside,
    watch: SdlcWatch,
    *,
    watch_seconds: int | None = None,
    check_seconds: int | None = None,
) -> str:
    request = watching.request_of(watch)
    if watch_seconds is not None and check_seconds is not None:
        request = WatchRequest(str(watch.id), watch_seconds, check_seconds)
    acts = activities(session_factory, outside)
    async with Worker(
        env.client,
        task_queue=QUEUE,
        workflows=[OversightWatchWorkflow],
        activities=[
            acts.check_oversight_watch,
            acts.close_watched_incident,
            acts.write_watch_knowledge,
            acts.post_watch_closure,
            acts.end_watch_on_recurrence,
        ],
    ):
        result: str = await env.client.execute_workflow(
            "OversightWatchWorkflow",
            request,
            id=watching.workflow_id_for(watch.id),
            task_queue=QUEUE,
            result_type=str,
        )
    return result


async def resolved_fix(session_factory: Factory, **item_changes: Any) -> tuple[Fix, SdlcWatch]:
    """An incident whose code fix the service reported resolved, with the watch begun."""
    fix = await approved_fix(session_factory, status="RESOLVED", **item_changes)
    return fix, await begin(session_factory, fix)


async def begin(session_factory: Factory, fix: Fix) -> SdlcWatch:
    async with session_factory() as session:
        incident = await IncidentTimeline(session).lock(uuid.UUID(fix.incident_id))
        item = await session.get(SdlcWorkItem, fix.item_id)
        assert incident is not None and item is not None
        item.summary = {"plan": "Back off between retries", "change_summary": "Retry with backoff"}
        row = await watching.begin(
            session,
            incident,
            item,
            {
                "error_signature": "sig-7d1e",
                "merge_sha": "9f2c1ab",
                "pr_url": PR_URL,
                "deployed_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
                "evidence": "The reproduction no longer fails",
            },
            datetime.now(UTC),
        )
        await session.commit()
        return row


async def repeat_detection(session_factory: Factory, fix: Fix) -> None:
    """The rule fires again on the incident after the deploy."""
    async with session_factory() as session:
        await IncidentTimeline(session).append(
            uuid.UUID(fix.incident_id),
            "DETECTION_GROUPED",
            actor=AuditActor.system("detection"),
            data={"detection_count": 2},
            occurred_at=datetime.now(UTC) + timedelta(minutes=1),
        )
        await session.commit()


async def reload(
    session_factory: Factory, fix: Fix, watch: SdlcWatch
) -> tuple[Incident, SdlcWatch]:
    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(fix.incident_id))
        row = await session.get(SdlcWatch, watch.id)
        assert incident is not None and row is not None
        return incident, row


async def timeline(session_factory: Factory, fix: Fix, *types: str) -> list[IncidentEvent]:
    async with session_factory() as session:
        return list(
            await session.scalars(
                select(IncidentEvent)
                .where(
                    IncidentEvent.incident_id == uuid.UUID(fix.incident_id),
                    IncidentEvent.type.in_(types),
                )
                .order_by(IncidentEvent.seq)
            )
        )


async def item_count(session_factory: Factory, fix: Fix) -> int:
    async with session_factory() as session:
        return int(
            await session.scalar(
                select(func.count())
                .select_from(SdlcWorkItem)
                .where(SdlcWorkItem.incident_id == uuid.UUID(fix.incident_id))
            )
            or 0
        )


# --- green: close, knowledge, ledger ---


async def test_the_ledger_is_told_under_the_incident_id_the_work_item_was_submitted_with(
    session_factory: Factory, outside: Outside
) -> None:
    """The service keys its ledgers by the `incident_id` of the submitted work item (the incident's
    UUID), so the closure goes to that, not to the incident key (found by the e2e run against the
    real service: 404 `incident_not_found`)."""
    fix, watch = await resolved_fix(session_factory)
    async with session_factory() as session:
        item = await session.get(SdlcWorkItem, fix.item_id)
        assert item is not None
        item.request = {"incident_id": fix.incident_id}
        await session.commit()

    done = await activities(session_factory, outside).post_watch_closure(
        WatchEnd(watch_id=str(watch.id), status="closed")
    )

    assert done is True and fix.incident_id != fix.incident_key
    assert outside.ledger_paths == [f"/v1/incidents/{fix.incident_id}/closure"]


async def test_a_green_watch_closes_the_incident_writes_knowledge_and_tells_the_ledger(
    env: WorkflowEnvironment, session_factory: Factory, outside: Outside
) -> None:
    fix, watch = await resolved_fix(session_factory)
    assert watch.status == "watching"
    assert (watch.watch_until - watch.started_at).total_seconds() == 7 * DAY
    assert watch.check_every_seconds == DAY

    assert await run_watch(env, session_factory, outside, watch) == "closed"

    incident, row = await reload(session_factory, fix, watch)
    assert (incident.status, incident.close_reason) == ("RESOLVED", "code_fix_verified")
    assert incident.closed_at is not None
    assert (row.status, row.checks_done) == ("closed", 7)
    assert row.last_check is not None and row.last_check["recurred"] is False
    assert row.kb_written_at is not None and row.ledger_notified_at is not None
    (closed,) = await timeline(session_factory, fix, "OVERSIGHT_WATCH_CLOSED")
    assert closed.data["merge_sha"] == "9f2c1ab" and closed.data["pr_url"] == PR_URL
    # the incident's own workflow is let go
    assert [(wid, req.actor) for wid, req in outside.closed] == [
        (fix.workflow_id, "system:oversight")
    ]
    # the ledger is told: closed, by Oversight, with a note
    assert outside.ledger_paths == [f"/v1/incidents/{fix.incident_key}/closure"]
    (closure,) = outside.ledger
    assert (closure["status"], closure["by"]) == ("closed", "aegis-oversight")
    assert "9f2c1ab" in closure["note"] and PR_URL in closure["note"]
    # the knowledge entry: problem, cause, steps, fix, pull request, merge SHA
    (record,) = outside.knowledge
    assert record["resolution_type"] == "code_fix" and record["verification_outcome"] == "verified"
    assert record["mr"] == PR_URL and record["error_text"] == "sig-7d1e"
    for part in ("Problem:", "Steps taken: Back off", "Fix: Retry with backoff", "9f2c1ab", PR_URL):
        assert part in record["resolution"]
    assert record["root_cause"]
    # what the console reads
    shown = watch_read(row)
    assert shown is not None
    assert (shown.status, shown.knowledge_written, shown.ledger_notified) == ("closed", True, True)


async def test_ledger_trouble_is_retried_and_never_reopens_anything(
    env: WorkflowEnvironment, session_factory: Factory, outside: Outside
) -> None:
    fix, watch = await resolved_fix(session_factory)
    outside.ledger_down = 2

    result = await run_watch(
        env, session_factory, outside, watch, watch_seconds=2 * DAY, check_seconds=DAY
    )

    assert result == "closed"
    incident, row = await reload(session_factory, fix, watch)
    assert (incident.status, row.status) == ("RESOLVED", "closed")
    assert len(outside.ledger) == 1  # delivered once the service answered again
    assert row.ledger_notified_at is not None and row.last_error is None
    assert await timeline(session_factory, fix, "OVERSIGHT_WATCH_REOPENED") == []


async def test_a_ledger_refusal_that_cannot_change_still_ends_the_watch(
    env: WorkflowEnvironment, session_factory: Factory, outside: Outside
) -> None:
    fix, watch = await resolved_fix(session_factory)
    outside.ledger_refuses = True

    result = await run_watch(
        env, session_factory, outside, watch, watch_seconds=DAY, check_seconds=DAY
    )

    assert result == "closed"
    incident, row = await reload(session_factory, fix, watch)
    assert (incident.status, row.status) == ("RESOLVED", "closed")
    assert row.ledger_notified_at is None and row.last_error is not None
    assert row.last_error.startswith("not_found")


# --- recurrence: reopen once, then flag ---


async def test_a_recurrence_reopens_the_incident_for_approval_without_knowledge(
    env: WorkflowEnvironment, session_factory: Factory, outside: Outside
) -> None:
    fix, watch = await resolved_fix(session_factory)
    await repeat_detection(session_factory, fix)

    assert await run_watch(env, session_factory, outside, watch) == "reopened"

    incident, row = await reload(session_factory, fix, watch)
    # still open, waiting where a person approves a new code fix; the watch stopped at the first
    # check
    assert incident.status == "AWAITING_CODE_FIX" and incident.closed_at is None
    assert (row.status, row.checks_done) == ("reopened", 1)
    (reopened,) = await timeline(session_factory, fix, "OVERSIGHT_WATCH_REOPENED")
    assert reopened.data["evidence"]["source"] == "repeat_detections"
    assert "new code fix" in reopened.data["next_step"]
    assert await timeline(session_factory, fix, "OVERSIGHT_WATCH_FLAGGED") == []
    (closure,) = outside.ledger
    assert (closure["status"], closure["by"]) == ("reopened", "aegis-oversight")
    assert outside.knowledge == [] and outside.closed == []
    # nothing is submitted without a person's approval (the old approval covered the old item)
    assert await item_count(session_factory, fix) == 1


async def test_a_new_incident_with_the_same_error_counts_as_a_recurrence(
    env: WorkflowEnvironment, session_factory: Factory, outside: Outside
) -> None:
    fix, watch = await resolved_fix(session_factory)
    other = await approved_fix(session_factory, entity="STG_O2C_ORDERS_2", work_item_id="wi-other")
    async with session_factory() as session:
        # the same application's incident, raised after the deploy, whose title holds the signature
        await session.execute(
            update(Incident)
            .where(Incident.id == uuid.UUID(other.incident_id))
            .values(title="Loader failed: sig-7D1E again", first_seen_at=datetime.now(UTC))
        )
        await session.commit()

    assert await run_watch(env, session_factory, outside, watch) == "reopened"

    _, row = await reload(session_factory, fix, watch)
    assert row.last_check is not None
    assert row.last_check["evidence"]["source"] == "new_incident"
    assert row.last_check["evidence"]["incident_keys"] == [other.incident_key]


async def test_a_second_recurrence_is_flagged_for_a_person_and_nothing_is_resubmitted(
    env: WorkflowEnvironment, session_factory: Factory, outside: Outside
) -> None:
    fix, first = await resolved_fix(session_factory)
    await repeat_detection(session_factory, fix)
    assert await run_watch(env, session_factory, outside, first) == "reopened"
    outside.ledger.clear()
    # a person approved a new fix; it was deployed and resolved, and the watch began again
    async with session_factory() as session:
        approval = uuid.uuid4()
        second_item = SdlcWorkItem(
            id=uuid.uuid4(),
            incident_id=uuid.UUID(fix.incident_id),
            approval_id=approval,
            work_item_id="wi-0002",
            idempotency_key=f"aegis-code-fix:{approval}",
            status="RESOLVED",
            round=1,
            approver="approver@aegis.test",
            requester="operator@aegis.test",
            approval_reason="Try again",
            repository="rite/ritesync",
            base_branch="main",
            request={},
            attempts=0,
        )
        session.add(second_item)
        await session.commit()
    again = Fix(
        incident_id=fix.incident_id,
        incident_key=fix.incident_key,
        approval_id=str(approval),
        item_id=second_item.id,
        workflow_id=fix.workflow_id,
    )
    second = await begin(session_factory, again)
    assert second.earlier_reopens == 1
    async with session_factory() as session:
        await IncidentTimeline(session).append(
            uuid.UUID(fix.incident_id),
            "DETECTION_GROUPED",
            actor=AuditActor.system("detection"),
            data={"detection_count": 3},
            occurred_at=datetime.now(UTC) + timedelta(minutes=2),
        )
        await session.commit()

    assert await run_watch(env, session_factory, outside, second) == "flagged"

    incident, row = await reload(session_factory, fix, second)
    assert row.status == "flagged" and incident.status == "AWAITING_CODE_FIX"
    (flagged,) = await timeline(session_factory, fix, "OVERSIGHT_WATCH_FLAGGED")
    assert "person must look" in flagged.data["next_step"]
    assert len(await timeline(session_factory, fix, "OVERSIGHT_WATCH_REOPENED")) == 1
    assert [c["status"] for c in outside.ledger] == ["reopened"]
    assert outside.knowledge == []
    assert await item_count(session_factory, fix) == 2  # no third work item was made


# --- the settings ---


def test_the_defaults_are_seven_days_and_daily() -> None:
    fields = Settings.model_fields
    assert fields["sdlc_watch_seconds"].default == 7 * DAY
    assert fields["sdlc_watch_check_seconds"].default == DAY


async def test_the_settings_shorten_the_watch(
    env: WorkflowEnvironment,
    session_factory: Factory,
    outside: Outside,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "sdlc_watch_seconds", 120)
    monkeypatch.setattr(settings, "sdlc_watch_check_seconds", 45)
    fix, watch = await resolved_fix(session_factory)
    request = watching.request_of(watch)
    assert (request.watch_seconds, request.check_seconds) == (120, 45)

    assert await run_watch(env, session_factory, outside, watch) == "closed"

    _, row = await reload(session_factory, fix, watch)
    assert row.checks_done == 3  # at 45 s, 90 s and the end at 120 s
    assert row.status == "closed"
