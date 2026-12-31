"""Approve and run against PostgreSQL: the executor's activities call the mock RiteSync
endpoint in-process, the gate is the independent oracle, and approvals go through the API.

Together these cover the Phase 2 done-when: self-approval refused, the first decision wins,
the kill switch refuses a call within 2 seconds, an approved A01 runs and is verified, and
every request, decision, execution and result has its own audit block.
"""

import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.approvals import ApprovalActivities
from app.activities.executor import ExecutorActivities, ExecutorConfig
from app.activities.incidents import IncidentActivities
from app.api.v1.approvals import get_approval_signaller
from app.main import app
from app.models.action_run import ActionRun
from app.models.approval import Approval
from app.models.decision import ActionDecision
from app.models.fix_history import FixHistory
from app.services import approval_integrity
from app.services.sessions import CSRF_HEADER, SESSION_COOKIE, csrf_token_for
from app.workflows.types import (
    ActionRequest,
    ActionRunRef,
    ApprovalDecision,
    ApprovalOutcome,
    ApprovalStateChange,
    CloseIncidentRequest,
    ExecuteResult,
    FinishActionRequest,
    PollResult,
    PrepareResult,
    RecordDecisionRequest,
    ResolveRequest,
)
from tests.fakes import OracleGate, run_activity
from tests.helpers import auth_headers, sessions_in_use
from tests.incident_helpers import (
    audit_count,
    execute_sql,
    load_incident,
    raise_incident,
    set_mode,
    timeline_types,
)
from tests.mock_product import ENDPOINTS, executions, fresh_mock, make_signer
from tests.test_remediation_agent import propose

RAISED_BY = "operator@aegis.test"  # the actor tests.incident_helpers.detection uses


def make_executor(session_factory: async_sessionmaker[AsyncSession]) -> ExecutorActivities:
    signer = make_signer()
    return ExecutorActivities(
        session_factory,
        OracleGate().gate,
        config=ExecutorConfig(
            endpoints=ENDPOINTS,
            max_runtime_seconds=600,
            escalate_after_seconds=4 * 3600,
            expire_after_seconds=24 * 3600,
        ),
        signer=lambda: signer,
        transport=fresh_mock(signer),
    )


async def awaiting_approval(
    session_factory: async_sessionmaker[AsyncSession],
    executor: ExecutorActivities,
    **changes: Any,
) -> tuple[str, PrepareResult]:
    """An F01 incident in Supervised LOCAL_STACK, with its A01 approval requested."""
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory, **changes)
    proposed = await propose(session_factory, OracleGate(), incident_id, 1)
    assert (proposed.outcome, proposed.check, proposed.next_step) == (
        "NEEDS_APPROVAL",
        7,
        "request_approval",
    )
    prepared: PrepareResult = await run_activity(
        executor.prepare_action,
        ActionRequest(incident_id=incident_id, attempt=1, decision_seq=1, needs_approval=True),
    )
    assert prepared.status == "ready", prepared
    return incident_id, prepared


async def decide(
    session_factory: async_sessionmaker[AsyncSession],
    prepared: PrepareResult,
    *,
    approve: bool = True,
    actor: str = "admin@aegis.test",
) -> ApprovalOutcome:
    assert prepared.approval is not None
    outcome: ApprovalOutcome = await run_activity(
        ApprovalActivities(session_factory).record_approval_decision,
        RecordDecisionRequest(
            approval_id=prepared.approval.approval_id,
            decision=ApprovalDecision(approve=approve, actor=actor, reason="Checked the table"),
        ),
    )
    return outcome


async def execute(executor: ExecutorActivities, prepared: PrepareResult) -> ExecuteResult:
    assert prepared.action_run_id is not None
    result: ExecuteResult = await run_activity(
        executor.execute_action, ActionRunRef(action_run_id=prepared.action_run_id)
    )
    return result


async def finish(
    executor: ExecutorActivities, prepared: PrepareResult, result: str, reason: str, **kw: Any
) -> None:
    assert prepared.action_run_id is not None
    await run_activity(
        executor.finish_action,
        FinishActionRequest(
            action_run_id=prepared.action_run_id, result=result, reason=reason, **kw
        ),
    )


async def action_run(
    session_factory: async_sessionmaker[AsyncSession], prepared: PrepareResult
) -> ActionRun:
    async with session_factory() as session:
        run = await session.get(ActionRun, uuid.UUID(str(prepared.action_run_id)))
        assert run is not None
        return run


async def approval_row(
    session_factory: async_sessionmaker[AsyncSession], prepared: PrepareResult
) -> Approval:
    assert prepared.approval is not None
    async with session_factory() as session:
        approval = await session.get(Approval, uuid.UUID(prepared.approval.approval_id))
        assert approval is not None
        return approval


@pytest.fixture
def signalled(
    session_factory: async_sessionmaker[AsyncSession],
) -> Iterator[list[tuple[str, ApprovalDecision]]]:
    """The API's decisions go straight to the approval activity, as the workflow would."""
    calls: list[tuple[str, ApprovalDecision]] = []
    activities = ApprovalActivities(session_factory)

    async def signal(workflow_id: str, decision: ApprovalDecision) -> None:
        calls.append((workflow_id, decision))
        await run_activity(
            activities.record_approval_decision,
            RecordDecisionRequest(approval_id=workflow_id.split(":", 1)[1], decision=decision),
        )

    app.dependency_overrides[get_approval_signaller] = lambda: signal
    try:
        yield calls
    finally:
        app.dependency_overrides.pop(get_approval_signaller, None)


# --- Requesting approval ---


async def test_preparing_opens_an_approval_with_the_exact_call(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    incident_id, prepared = await awaiting_approval(session_factory, executor)

    assert prepared.approval is not None
    assert prepared.approval.barred == ["system:aegis-planning", RAISED_BY]
    approval = await approval_row(session_factory, prepared)
    assert (approval.state, approval.action_code, approval.gate_check) == ("pending", "A01", 7)
    assert approval.parameters == {"table": "STG_O2C_ORDERS"}
    assert approval.preview["url"] == "http://ritesync-mock.test/aegis/actions/A01"
    assert approval.preview["idempotency_key"] == f"action:{incident_id}:1"
    assert (approval.precondition_ok, approval.raised_by) == (True, RAISED_BY)
    assert (approval.expires_at - approval.requested_at).total_seconds() == 24 * 3600
    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("AWAITING_APPROVAL", "awaiting_approval")
    assert (await timeline_types(session_factory, incident_id))[-1] == "APPROVAL_REQUESTED"
    assert await audit_count(session_factory, "APPROVAL_REQUESTED") == 1
    assert executions() == {}


async def test_preparing_again_returns_the_same_attempt(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    incident_id, prepared = await awaiting_approval(session_factory, executor)

    again: PrepareResult = await run_activity(
        executor.prepare_action,
        ActionRequest(incident_id=incident_id, attempt=1, decision_seq=1, needs_approval=True),
    )

    assert again.action_run_id == prepared.action_run_id
    assert again.approval == prepared.approval
    async with session_factory() as session:
        approvals = (await session.execute(select(Approval))).scalars().all()
    assert len(approvals) == 1


async def test_one_live_action_per_entity(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    other_id, _ = await raise_incident(session_factory, entity="STG_AR_INVOICES")
    # Another action already holds STG_O2C_ORDERS.
    await execute_sql(
        session_factory,
        "INSERT INTO action_runs (id, incident_id, attempt, action_code, product, environment, "
        "entity, parameters, idempotency_key, status) VALUES (gen_random_uuid(), :incident, 1, "
        "'A01', 'RITESYNC', 'LOCAL_STACK', 'STG_O2C_ORDERS', CAST('{}' AS jsonb), 'other', "
        "'running')",
        incident=uuid.UUID(other_id),
    )
    incident_id, _ = await raise_incident(session_factory)
    await propose(session_factory, OracleGate(), incident_id, 1)

    busy: PrepareResult = await run_activity(
        executor.prepare_action,
        ActionRequest(incident_id=incident_id, attempt=1, decision_seq=1, needs_approval=True),
    )

    assert (busy.status, busy.action_run_id) == ("entity_busy", None)


async def test_without_the_execute_flag_nothing_is_requested(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    await execute_sql(
        session_factory,
        "UPDATE feature_flags SET enabled = false WHERE flag = 'planning.execute'",
    )
    incident_id, _ = await raise_incident(session_factory)

    result = await propose(session_factory, OracleGate(), incident_id, 1)

    assert (result.outcome, result.next_step) == ("NEEDS_APPROVAL", "none")
    assert (await load_incident(session_factory, incident_id)).status == "LOGGED_ONLY"


# --- Deciding through the API ---


async def test_self_approval_is_refused(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    signalled: list[tuple[str, ApprovalDecision]],
) -> None:
    _, prepared = await awaiting_approval(session_factory, make_executor(session_factory))
    assert prepared.approval is not None
    headers = await auth_headers(db_client, "Operator")  # operator@aegis.test raised it

    resp = await db_client.post(
        f"/api/v1/approvals/{prepared.approval.approval_id}:approve",
        json={"reason": "Approving my own"},
        headers=headers,
    )

    assert (resp.status_code, resp.json()["error"]["code"]) == (403, "SELF_APPROVAL")
    assert signalled == []
    assert (await approval_row(session_factory, prepared)).state == "pending"
    assert await audit_count(session_factory, "AUTH_ACCESS_DENIED") == 1

    # Review E2E-04: the same person with their e-mail in another case is still refused.
    raw, _ = await sessions_in_use().create(
        provider="password",
        subject=RAISED_BY.upper(),
        email=RAISED_BY.upper(),
        name="Operator",
        roles=["Operator"],
        auth_time=datetime.now(UTC),
    )
    resp = await db_client.post(
        f"/api/v1/approvals/{prepared.approval.approval_id}:approve",
        json={"reason": "Approving my own"},
        headers={"Cookie": f"{SESSION_COOKIE}={raw}", CSRF_HEADER: csrf_token_for(raw)},
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (403, "SELF_APPROVAL")
    assert signalled == []


async def test_approval_is_recorded_and_the_first_decision_wins(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    signalled: list[tuple[str, ApprovalDecision]],
) -> None:
    _, prepared = await awaiting_approval(session_factory, make_executor(session_factory))
    assert prepared.approval is not None
    url = f"/api/v1/approvals/{prepared.approval.approval_id}"

    no_reason = await db_client.post(
        f"{url}:approve", json={}, headers=await auth_headers(db_client, "Admin")
    )
    assert no_reason.status_code == 422

    approved = await db_client.post(
        f"{url}:approve",
        json={"reason": "Lock confirmed by DBA"},
        headers=await auth_headers(db_client, "Admin"),
    )
    assert approved.status_code == 200, approved.text
    data = approved.json()["data"]
    assert data["settled"] is True
    assert (data["approval"]["state"], data["approval"]["decided_by"]) == (
        "approved",
        "admin@aegis.test",
    )
    [(workflow_id, decision)] = signalled
    assert workflow_id == f"approval:{prepared.approval.approval_id}"
    assert (decision.approve, decision.reason) == (True, "Lock confirmed by DBA")

    late = await db_client.post(
        f"{url}:reject",
        json={"reason": "Too risky"},
        headers=await auth_headers(db_client, "OnCall"),
    )
    assert (late.status_code, late.json()["error"]["code"]) == (409, "ALREADY_DECIDED")
    assert await audit_count(session_factory, "ACTION_APPROVED") == 1
    assert await audit_count(session_factory, "ACTION_REJECTED") == 0


async def test_pending_approvals_are_listed_with_their_incident(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id, prepared = await awaiting_approval(session_factory, make_executor(session_factory))
    headers = await auth_headers(db_client, "CodeOwner")

    pending = (await db_client.get("/api/v1/approvals", headers=headers)).json()["data"]
    on_incident = (
        await db_client.get(f"/api/v1/incidents/{incident_id}/approvals", headers=headers)
    ).json()["data"]

    [row] = pending
    assert prepared.approval is not None
    assert row["id"] == prepared.approval.approval_id
    assert row["incident_id"] == incident_id
    assert row["incident_key"].startswith("INC-F01-")
    assert row["priority"] == "MEDIUM"
    assert [a["id"] for a in on_incident] == [row["id"]]


# --- Executing ---


async def test_an_approved_action_runs_is_verified_and_resolves_the_incident(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    executor = make_executor(session_factory)
    incident_id, prepared = await awaiting_approval(session_factory, executor)
    await decide(session_factory, prepared)

    started = await execute(executor, prepared)

    assert started.status == "started"
    [(execution_id, execution)] = executions().items()
    assert started.execution_id == execution_id
    assert (execution["table"], execution["incident"]) == ("STG_O2C_ORDERS", incident_id)
    run = await action_run(session_factory, prepared)
    assert (run.status, run.execution_id) == ("running", execution_id)
    assert run.token_jti and run.call_attempted_at and run.started_at
    async with session_factory() as session:
        last_check = await session.get(ActionDecision, run.pre_execution_decision_id)
    assert last_check is not None
    assert (last_check.phase, last_check.outcome, last_check.check_no) == (
        "pre_execution",
        "RUN",
        10,
    )
    assert last_check.input is not None
    assert last_check.input["approval"] == {"present": True, "id": prepared.approval.approval_id}  # type: ignore[union-attr]
    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("EXECUTING", "running")

    # The product can't recall a call, so the incident can't be closed while it runs.
    closing = await db_client.post(
        f"/api/v1/incidents/{incident_id}:close",
        json={"reason": "Never mind"},
        headers=await auth_headers(db_client, "Admin"),
    )
    assert (closing.status_code, closing.json()["error"]["code"]) == (409, "ACTION_IN_PROGRESS")

    polls = [
        await run_activity(executor.poll_execution, ActionRunRef(str(prepared.action_run_id)))
        for _ in range(2)
    ]
    assert polls == [PollResult(status="running"), PollResult(status="succeeded")]
    await finish(executor, prepared, "verified", "product_reported_success")
    await run_activity(
        IncidentActivities(session_factory).resolve_incident,
        ResolveRequest(incident_id=incident_id, action_run_id=str(prepared.action_run_id)),
    )

    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.close_reason, incident.outcome) == (
        "RESOLVED",
        "action_verified",
        "ran_verified",
    )
    async with session_factory() as session:
        record = (
            await session.execute(select(FixHistory).where(FixHistory.incident_id == incident.id))
        ).scalar_one()
    assert (record.resolution_type, record.verified, record.review_status) == (
        "action",
        True,
        "not_required",
    )
    assert record.knowledge_eligible is True
    assert (await action_run(session_factory, prepared)).detail == {
        "product_detail": {"table": "STG_O2C_ORDERS", "dry_run": False}
    }

    types = await timeline_types(session_factory, incident_id)
    for entry in (
        "APPROVAL_REQUESTED",
        "APPROVAL_DECIDED",
        "ACTION_STARTED",
        "ACTION_SUCCEEDED",
        "RESOLVED",
        "RESOLUTION_RECORDED",
    ):
        assert types.count(entry) == 1, entry
    for block in (
        "APPROVAL_REQUESTED",
        "ACTION_APPROVED",
        "ACTION_EXECUTED",
        "ACTION_VERIFIED",
        "INCIDENT_RESOLVED",
        "RESOLUTION_RECORDED",
    ):
        assert await audit_count(session_factory, block) == 1, block
    verify = await db_client.get(
        "/api/v1/audit/verify", headers=await auth_headers(db_client, "Admin")
    )
    assert verify.json()["data"]["valid"] is True

    actions = (
        await db_client.get(
            f"/api/v1/incidents/{incident_id}/actions",
            headers=await auth_headers(db_client, "CodeOwner"),
        )
    ).json()["data"]
    assert [(a["attempt"], a["status"]) for a in actions] == [(1, "succeeded")]


async def test_an_approved_plan_runs_at_the_tier_it_was_proposed_at(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    """Found live (E2): a new anomaly's incident is tier `investigate` and Planning proposes its
    plan at `approve`. The last check before the call must ask at the proposal's tier: asked at
    the incident's, the gate answered NO_ACTION (manual_tier) and refused what a person approved."""
    executor = make_executor(session_factory)
    incident_id, prepared = await awaiting_approval(session_factory, executor)
    approval = await approval_row(session_factory, prepared)
    await execute_sql(
        session_factory,
        "UPDATE action_decisions SET tier = 'approve' WHERE id = :id",
        id=approval.decision_id,
    )
    await execute_sql(
        session_factory,
        "UPDATE incidents SET tier = 'investigate' WHERE id = :id",
        id=uuid.UUID(incident_id),
    )
    await decide(session_factory, prepared)

    started = await execute(executor, prepared)

    assert started.status == "started", started
    run = await action_run(session_factory, prepared)
    async with session_factory() as session:
        last_check = await session.get(ActionDecision, run.pre_execution_decision_id)
    assert last_check is not None
    assert (last_check.outcome, last_check.check_no) == ("RUN", 10)
    assert last_check.input is not None and last_check.input["tier"] == "approve"


async def test_a_retried_call_runs_nothing_twice(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    _, prepared = await awaiting_approval(session_factory, executor)
    await decide(session_factory, prepared)

    first = await execute(executor, prepared)
    retried = await execute(executor, prepared)

    assert first.execution_id == retried.execution_id
    assert len(executions()) == 1


async def test_kill_switch_refuses_the_call_within_two_seconds(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    incident_id, prepared = await awaiting_approval(session_factory, executor)
    await decide(session_factory, prepared)

    await execute_sql(session_factory, 'UPDATE killswitch_state SET "on" = true')
    flipped = time.perf_counter()
    refused = await execute(executor, prepared)
    elapsed = time.perf_counter() - flipped

    assert (refused.status, refused.reason, refused.wait) == (
        "refused",
        "killswitch",
        "killswitch_released",
    )
    assert elapsed < 2
    assert executions() == {}
    await finish(executor, prepared, "refused", "killswitch", wait="killswitch_released")
    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("HELD", "refused")
    assert (await action_run(session_factory, prepared)).status == "refused"
    assert await audit_count(session_factory, "ACTION_REFUSED") == 1


async def test_a_paused_agent_is_refused_at_the_last_check(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    _, prepared = await awaiting_approval(session_factory, executor)
    await decide(session_factory, prepared)
    await execute_sql(session_factory, "UPDATE agent_controls SET paused = true")

    refused = await execute(executor, prepared)

    assert (refused.status, refused.reason, refused.wait) == (
        "refused",
        "agent_paused",
        "agent_resumed",
    )
    assert executions() == {}


async def test_an_unapproved_action_is_not_called(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    _, prepared = await awaiting_approval(session_factory, executor)

    refused = await execute(executor, prepared)

    assert (refused.status, refused.reason) == ("refused", "not_approved")
    assert executions() == {}


async def test_precondition_no_longer_holding_stops_the_call(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    incident_id, prepared = await awaiting_approval(
        session_factory, executor, entity="PRECONDITION_FAILS"
    )
    approval = await approval_row(session_factory, prepared)
    assert approval.precondition_ok is False
    await decide(session_factory, prepared)

    result = await execute(executor, prepared)

    assert (result.status, result.reason) == ("precondition_failed", "precondition_failed")
    assert executions() == {}
    await finish(executor, prepared, "precondition_failed", "precondition_failed")
    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("OPEN", "precondition_failed")
    run = await action_run(session_factory, prepared)
    assert run.status == "precondition_failed"
    assert run.note and "re-queueable" in run.note
    assert await audit_count(session_factory, "ACTION_PRECONDITION_FAILED") == 1


async def test_a_failed_action_marks_the_incident_failed_for_people(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    incident_id, prepared = await awaiting_approval(session_factory, executor, entity="FAIL_ME")
    await decide(session_factory, prepared)
    assert (await execute(executor, prepared)).status == "started"

    ref = ActionRunRef(str(prepared.action_run_id))
    statuses = [(await run_activity(executor.poll_execution, ref)).status for _ in range(2)]
    assert statuses == ["running", "failed"]
    await finish(executor, prepared, "failed", "product_reported_failure")

    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("FAILED", "ran_failed")
    assert await audit_count(session_factory, "ACTION_FAILED") == 1

    await run_activity(
        IncidentActivities(session_factory).close_incident,
        CloseIncidentRequest(
            incident_id=incident_id,
            close_reason="closed_by_user",
            actor="operator2@aegis.test",
            actor_type="user",
            reason="Re-queued by hand",
        ),
    )
    async with session_factory() as session:
        record = (
            await session.execute(
                select(FixHistory).where(FixHistory.incident_id == uuid.UUID(incident_id))
            )
        ).scalar_one()
    assert (record.resolution_type, record.outcome, record.review_status) == (
        "action",
        "action_failed",
        "needs_review",
    )


async def test_a_rejection_keeps_the_incident_open_with_its_reason(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    signalled: list[tuple[str, ApprovalDecision]],
) -> None:
    """G28: rejected, the incident is open again, for people to decide what next."""
    executor = make_executor(session_factory)
    incident_id, prepared = await awaiting_approval(session_factory, executor)
    assert prepared.approval is not None

    rejected = await db_client.post(
        f"/api/v1/approvals/{prepared.approval.approval_id}:reject",
        json={"reason": "Batch window is closing"},
        headers=await auth_headers(db_client, "SecOps"),  # every role decides (G29)
    )
    assert rejected.status_code == 200, rejected.text
    await finish(executor, prepared, "rejected", "Batch window is closing")

    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome, incident.close_reason) == ("OPEN", "rejected", None)
    approval = await approval_row(session_factory, prepared)
    assert (approval.state, approval.decision_reason) == ("rejected", "Batch window is closing")
    assert (await action_run(session_factory, prepared)).status == "abandoned"
    assert executions() == {}
    assert await audit_count(session_factory, "ACTION_REJECTED") == 1


async def test_whoever_confirmed_the_incident_can_t_approve_its_proposal(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    signalled: list[tuple[str, ApprovalDecision]],
) -> None:
    """G30: a person who caused the proposal is its requester; the fault's tier stays."""
    from app.activities.remediation import RemediationActivities
    from app.models.decision import ActionDecision
    from app.workflows.types import ProposeRequest, ProposeResult

    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory)
    proposed: ProposeResult = await run_activity(
        RemediationActivities(session_factory, OracleGate().gate).propose_action,
        ProposeRequest(
            incident_id=incident_id,
            decision_seq=1,
            requested_by="admin@aegis.test",
            reason="It is real",
            caused_by="confirmed",
        ),
    )
    assert (proposed.check, proposed.next_step) == (7, "request_approval")  # tier auto, as before
    async with session_factory() as session:
        decision = (await session.execute(select(ActionDecision))).scalar_one()
    assert decision.input is not None and decision.input["tier"] == "auto"
    assert "PLAN_REQUESTED" not in await timeline_types(session_factory, incident_id)

    executor = make_executor(session_factory)
    prepared: PrepareResult = await run_activity(
        executor.prepare_action,
        ActionRequest(incident_id=incident_id, attempt=1, decision_seq=1, needs_approval=True),
    )
    assert prepared.approval is not None and "admin@aegis.test" in prepared.approval.barred
    resp = await db_client.post(
        f"/api/v1/approvals/{prepared.approval.approval_id}:approve",
        json={"reason": "Approving what I confirmed"},
        headers=await auth_headers(db_client, "Admin"),
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (403, "SELF_APPROVAL")
    assert "You caused this proposal" in resp.json()["error"]["message"]


async def test_an_expired_approval_returns_the_incident_to_open(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    incident_id, prepared = await awaiting_approval(session_factory, executor)
    assert prepared.approval is not None
    activities = ApprovalActivities(session_factory)

    escalated: ApprovalOutcome = await run_activity(
        activities.escalate_approval, prepared.approval.approval_id
    )
    expired: ApprovalOutcome = await run_activity(
        activities.expire_approval, prepared.approval.approval_id
    )
    late: ApprovalOutcome = await run_activity(
        activities.cancel_approval,
        ApprovalStateChange(approval_id=prepared.approval.approval_id, reason="too late"),
    )
    await finish(executor, prepared, "expired", "Nobody decided")

    assert (escalated.state, expired.state, late.state) == ("pending", "expired", "expired")
    approval = await approval_row(session_factory, prepared)
    assert approval.escalated_at is not None
    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("OPEN", "expired")
    assert await audit_count(session_factory, "APPROVAL_ESCALATED") == 1
    assert await audit_count(session_factory, "APPROVAL_EXPIRED") == 1
    assert await audit_count(session_factory, "APPROVAL_CANCELLED") == 0


# --- The approval's seal: a database edit alone is never a yes (SEC-A) ---


async def test_a_decided_approval_is_sealed(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    _, prepared = await awaiting_approval(session_factory, executor)
    await decide(session_factory, prepared)

    async with session_factory() as session:
        approval = await session.get(Approval, uuid.UUID(prepared.approval.approval_id))  # type: ignore[union-attr]
    assert approval is not None and approval.decision_mac
    assert approval_integrity.check(approval) is None


async def test_an_approval_set_to_approved_in_the_database_does_not_run(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    incident_id, prepared = await awaiting_approval(session_factory, executor)
    # What someone with write access to PostgreSQL could do: no seal, so no yes.
    await execute_sql(
        session_factory,
        "UPDATE approvals SET state = 'approved', decided_by = 'x@evil.test', "
        "decided_at = now(), decision_reason = 'forged' WHERE id = :id",
        id=uuid.UUID(prepared.approval.approval_id),  # type: ignore[union-attr]
    )
    before = await audit_count(session_factory, "ACTION_REFUSED")

    refused = await execute(executor, prepared)

    assert (refused.status, refused.reason) == ("refused", "approval_unsigned")
    assert executions() == {}
    assert "ACTION_REFUSED" in await timeline_types(session_factory, incident_id)
    assert await audit_count(session_factory, "ACTION_REFUSED") == before + 1


@pytest.mark.parametrize(
    "tamper",
    [
        "parameters = jsonb_set(parameters, '{table}', '\"OTHER_TABLE\"')",
        "decided_by = 'someone.else@aegis.test'",
        "decision_mac = repeat('0', 64)",
    ],
)
async def test_a_changed_approval_does_not_run(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None, tamper: str
) -> None:
    executor = make_executor(session_factory)
    _, prepared = await awaiting_approval(session_factory, executor)
    await decide(session_factory, prepared)
    await execute_sql(
        session_factory,
        f"UPDATE approvals SET {tamper} WHERE id = :id",
        id=uuid.UUID(prepared.approval.approval_id),  # type: ignore[union-attr]
    )

    refused = await execute(executor, prepared)

    assert (refused.status, refused.reason) == ("refused", "approval_seal_invalid")
    assert executions() == {}


async def test_an_approval_decided_before_seals_existed_does_not_run(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    _, prepared = await awaiting_approval(session_factory, executor)
    await decide(session_factory, prepared)
    await execute_sql(
        session_factory,
        "UPDATE approvals SET decision_mac = NULL WHERE id = :id",
        id=uuid.UUID(prepared.approval.approval_id),  # type: ignore[union-attr]
    )

    refused = await execute(executor, prepared)

    assert (refused.status, refused.reason) == ("refused", "approval_unsigned")
    assert executions() == {}


async def test_an_approval_with_no_key_is_held(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    executor = make_executor(session_factory)
    _, prepared = await awaiting_approval(session_factory, executor)
    await decide(session_factory, prepared)

    def lost() -> bytes:
        raise approval_integrity.ApprovalKeyUnavailableError("gone")

    monkeypatch.setattr(approval_integrity, "approval_key", lost)

    refused = await execute(executor, prepared)

    assert (refused.status, refused.reason) == ("refused", "approval_key_unavailable")
    assert executions() == {}
