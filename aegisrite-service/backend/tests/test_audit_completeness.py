"""Audit completeness (story 30, P4-05), against PostgreSQL: one recorded F01 case walked
from the signal to its resolution, every step's activity in the order the workflows call them.
The ledger has a block for every step, in order, and the chain verifies.

In a live run the solution is drafted beside the first proposal (G25), so SOLUTION_PROPOSED
may land either side of ACTION_DECIDED; here it is drafted first, as the plan lists it.
"""

import json

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import IncidentActivities
from app.detection.consumer import handle_candidate_message
from app.models.audit import AuditBlock
from app.services.audit_service import verify_chain_integrity
from app.workflows.types import (
    ActionRequest,
    ActionRunRef,
    IncidentRef,
    PrepareResult,
    ResolveRequest,
)
from tests.fakes import OracleGate, RecordingStarter, run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import load_incident, set_mode
from tests.mock_product import executions
from tests.test_approve_and_run import decide, execute, finish, make_executor
from tests.test_detection_activities import Starts
from tests.test_detection_activities import decide as decide_detection
from tests.test_recorded_cases import run_case
from tests.test_remediation_agent import propose
from tests.test_solution_activity import draft

# Signal to resolution, as the ledger names each step.
STEPS = [
    "CANDIDATE_RAISED",  # the pre-filter's candidate, recorded by the consumer
    "DETECTION_DECIDED",  # a known fault: open an incident
    "INCIDENT_DETECTED",
    "SOLUTION_PROPOSED",
    "ACTION_DECIDED",  # the gate: Supervised, so A01 needs a person (check 7)
    "APPROVAL_REQUESTED",
    "ACTION_APPROVED",
    "ACTION_EXECUTED",  # the last gate check passed and the product was called
    "ACTION_VERIFIED",
    "INCIDENT_RESOLVED",
    "RESOLUTION_RECORDED",
]


async def ledger(session_factory: async_sessionmaker[AsyncSession]) -> list[AuditBlock]:
    async with session_factory() as session:
        rows = await session.execute(select(AuditBlock).order_by(AuditBlock.sequence_number))
        return list(rows.scalars())


async def test_one_recorded_incident_leaves_every_step_in_the_ledger_in_order(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")

    # A recorded case -> ingest -> pre-filter, as the signals service runs it (story 06).
    [candidate] = run_case("f01")
    starts = Starts()
    await handle_candidate_message(
        candidate.model_dump_json().encode("utf-8"), session_factory=session_factory, starter=starts
    )
    [(_, _, ref, _)] = starts.calls

    # DetectionWorkflow decides (without a model, the fallback) and starts the incident.
    starter = RecordingStarter()
    decided = await decide_detection(session_factory, ref, starter)
    assert decided.outcome == "known_fault"
    [(_, _, detection)] = starter.calls

    # IncidentWorkflow: open it, draft its solution, ask the gate.
    opened: IncidentRef = await run_activity(
        IncidentActivities(session_factory).create_incident, detection
    )
    assert opened.incident_id is not None
    incident_id = opened.incident_id
    drafted = await draft(session_factory, incident_id)
    assert (drafted.recorded, drafted.rejected) == (True, False)
    proposed = await propose(session_factory, OracleGate(), incident_id, 1)
    assert (proposed.check, proposed.next_step) == (7, "request_approval")

    # ActionWorkflow: ask for approval, a person approves, run, verify; then resolve.
    executor = make_executor(session_factory)
    prepared: PrepareResult = await run_activity(
        executor.prepare_action,
        ActionRequest(incident_id=incident_id, attempt=1, decision_seq=1, needs_approval=True),
    )
    assert prepared.status == "ready", prepared
    assert (await decide(session_factory, prepared)).state == "approved"
    assert (await execute(executor, prepared)).status == "started"
    ref_run = ActionRunRef(str(prepared.action_run_id))
    polls = [(await run_activity(executor.poll_execution, ref_run)).status for _ in range(2)]
    assert polls == ["running", "succeeded"]
    await finish(executor, prepared, "verified", "product_reported_success")
    await run_activity(
        IncidentActivities(session_factory).resolve_incident,
        ResolveRequest(incident_id=incident_id, action_run_id=str(prepared.action_run_id)),
    )
    assert (await load_incident(session_factory, incident_id)).status == "RESOLVED"
    [(_, execution)] = executions().items()
    assert execution["incident"] == incident_id

    blocks = await ledger(session_factory)
    walked = [b.event_type for b in blocks]
    start = walked.index("CANDIDATE_RAISED")
    assert walked[start:] == STEPS, json.dumps(walked[start:], indent=1)
    # Each step names who did it: the system's agents, then the approver.
    actors = {b.event_type: b.actor for b in blocks[start:]}
    assert actors["ACTION_APPROVED"] == "admin@aegis.test"
    assert all(actors[step] for step in STEPS)
    assert verify_chain_integrity(blocks).valid

    verified = await db_client.get(
        "/api/v1/audit/verify", headers=await auth_headers(db_client, "Admin")
    )
    assert verified.json()["data"]["valid"] is True
