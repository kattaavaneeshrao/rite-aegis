"""A rule's plan proposed, approved once and run step by step, against PostgreSQL (story 21,
decision G22). The gate is the independent oracle; the RiteSync mock answers in-process.

F04 is the document's two-step fix: remove the leftover data model (A02, its path taken from
the error line), then an initial load (A03).
"""

from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.agent import Agent, AgentControl
from app.models.audit import AuditBlock
from app.models.decision import ActionDecision
from app.workflows.types import ActionRequest, PrepareResult
from tests.fakes import OracleGate, run_activity
from tests.incident_helpers import raise_incident, set_mode
from tests.test_approve_and_run import (
    action_run,
    approval_row,
    decide,
    execute,
    finish,
    make_executor,
)
from tests.test_remediation_agent import propose

OBJECT = "2404_0.xdm"
PATH = f"/~svc/ConverRiteTest/{OBJECT}"
XDM_LINE = (
    "Error While Creating the Data Model: PublicReportServiceImpl::executeCreateObject Failure: "
    f"due to object [{PATH}] already exists."
)


def f04(**changes: Any) -> dict[str, Any]:
    return {
        "rule": "F04",
        "entity": "PO_HEADERS_ALL",
        "summary": "Leftover data model for PO_HEADERS_ALL",
        "diagnostic_pack": {
            "evidence": [{"time": "2026-10-15T09:00:00Z", "line": XDM_LINE, "level": "error"}]
        },
    } | changes


async def proposal(session_factory: async_sessionmaker[AsyncSession]) -> ActionDecision:
    async with session_factory() as session:
        return (await session.execute(select(ActionDecision))).scalar_one()


async def test_f04_proposes_its_two_steps_with_the_object_from_the_error_line(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory, **f04())

    result = await propose(session_factory, OracleGate(), incident_id, 1)

    assert (result.outcome, result.check, result.next_step) == (
        "NEEDS_APPROVAL",
        7,
        "request_approval",
    )
    decision = await proposal(session_factory)
    assert decision.action_code == "A02"
    assert decision.plan is not None
    assert [(s["code"], s["parameters"], s["outcome"]) for s in decision.plan] == [
        ("A02", {"table": "PO_HEADERS_ALL", "object": OBJECT}, "NEEDS_APPROVAL"),
        ("A03", {"table": "PO_HEADERS_ALL"}, "NEEDS_APPROVAL"),
    ]
    assert decision.plan[0]["preview"] == (
        f"Delete {OBJECT} from the ConverRite folder of the BI Publisher catalog for PO_HEADERS_ALL"
    )
    async with session_factory() as session:
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "ACTION_DECIDED")
            )
        ).scalar_one()
    assert [step["code"] for step in block.payload["plan"]] == ["A02", "A03"]


async def test_one_approval_holds_every_steps_call_and_precondition(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory, **f04())
    await propose(session_factory, OracleGate(), incident_id, 1)

    prepared: PrepareResult = await run_activity(
        executor.prepare_action,
        ActionRequest(incident_id=incident_id, attempt=1, decision_seq=1, needs_approval=True),
    )

    assert (prepared.status, prepared.steps) == ("ready", 2)
    approval = await approval_row(session_factory, prepared)
    assert approval.action_code == "A02"
    assert approval.plan is not None
    assert [(s["step"], s["code"], s["precondition_ok"]) for s in approval.plan] == [
        (0, "A02", True),
        (1, "A03", True),
    ]
    assert approval.plan[1]["call"]["url"].endswith("/aegis/actions/A03")
    assert approval.plan[1]["verification"]
    assert approval.precondition_ok is True
    run = await action_run(session_factory, prepared)
    assert (run.step, run.action_code, run.parameters["object"]) == (0, "A02", OBJECT)


async def test_the_next_step_runs_under_the_plans_approval(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    executor = make_executor(session_factory)
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory, **f04())
    await propose(session_factory, OracleGate(), incident_id, 1)
    first: PrepareResult = await run_activity(
        executor.prepare_action,
        ActionRequest(incident_id=incident_id, attempt=1, decision_seq=1, needs_approval=True),
    )
    assert first.approval is not None
    await decide(session_factory, first)
    assert (await execute(executor, first)).status == "started"
    await finish(executor, first, "verified", "product_reported_success")

    second: PrepareResult = await run_activity(
        executor.prepare_action,
        ActionRequest(
            incident_id=incident_id,
            attempt=2,
            decision_seq=1,
            needs_approval=False,
            step=1,
            approval_id=first.approval.approval_id,
        ),
    )

    # No second approval: step 0's covers the plan.
    assert (second.status, second.approval, second.steps) == ("ready", None, 2)
    assert second.approval_id == first.approval.approval_id
    run = await action_run(session_factory, second)
    assert (run.step, run.action_code, str(run.approval_id)) == (
        1,
        "A03",
        first.approval.approval_id,
    )
    started = await execute(executor, second)
    assert started.status == "started", started


async def test_a_plan_the_evidence_cant_fill_proposes_nothing(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(
        session_factory, **f04(diagnostic_pack={"evidence": [{"line": "no object here"}]})
    )

    result = await propose(session_factory, OracleGate(), incident_id, 1)

    assert (result.outcome, result.reason, result.next_step) == (
        "NO_ACTION",
        "missing_parameters",
        "none",
    )
    async with session_factory() as session:
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "ACTION_DECIDED")
            )
        ).scalar_one()
    assert "xdm_object" in block.payload["note"]


async def test_a_step_off_the_allow_list_holds_the_whole_plan_for_an_admin(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    async with session_factory() as session:
        remediation = (
            await session.execute(select(Agent.id).where(Agent.key == "planning"))
        ).scalar_one()
        await session.execute(
            update(AgentControl)
            .where(AgentControl.agent_id == remediation)
            .values(allow_list=["A01", "A02"])
        )
        await session.commit()
    incident_id, _ = await raise_incident(session_factory, **f04())

    result = await propose(session_factory, OracleGate(), incident_id, 1)

    # A03 isn't allowed, so no approval can release the plan (check 5).
    assert (result.outcome, result.check, result.next_step) == ("NEEDS_APPROVAL", 5, "none")
    decision = await proposal(session_factory)
    assert decision.plan is not None
    assert [(s["code"], s["check"]) for s in decision.plan] == [("A02", 7), ("A03", 5)]


async def test_ritesync_may_propose_the_documents_actions(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Migration 0021 for the POC (product owner, 15 Oct 2026), which the per-test reset keeps."""
    async with session_factory() as session:
        allowed = (
            await session.execute(
                select(AgentControl.allow_list)
                .join(Agent, Agent.id == AgentControl.agent_id)
                .where(Agent.key == "planning", AgentControl.environment_id.is_(None))
            )
        ).scalar_one()
    assert sorted(allowed) == ["A01", "A02", "A03", "A04", "A05", "A06", "A08"]
