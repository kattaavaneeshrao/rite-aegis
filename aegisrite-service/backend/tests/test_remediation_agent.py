"""The planning agent's proposal step against PostgreSQL, with the oracle as the gate."""

import ast
import uuid
from pathlib import Path

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities import remediation
from app.activities.remediation import RemediationActivities
from app.models.agent import AgentRun, AgentStep
from app.models.decision import ActionDecision
from app.models.feature_flag import FeatureFlag
from app.models.killswitch import KillswitchState
from app.workflows import lifecycle
from app.workflows.types import ProposeRequest, ProposeResult
from tests.fakes import OracleGate, run_activity, unreachable_gate
from tests.incident_helpers import (
    audit_count,
    load_incident,
    raise_incident,
    set_mode,
    timeline_types,
)


async def propose(
    session_factory: async_sessionmaker[AsyncSession], gate: OracleGate, incident_id: str, seq: int
) -> ProposeResult:
    activities = RemediationActivities(session_factory, gate.gate)
    result: ProposeResult = await run_activity(
        activities.propose_action, ProposeRequest(incident_id=incident_id, decision_seq=seq)
    )
    return result


async def decisions(session_factory: async_sessionmaker[AsyncSession]) -> list[ActionDecision]:
    async with session_factory() as session:
        return list((await session.execute(select(ActionDecision))).scalars())


async def test_f01_in_shadow_would_run_a01(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    gate = OracleGate()

    result = await propose(session_factory, gate, incident_id, 1)

    assert (result.outcome, result.check, result.wait) == ("SHADOW", 4, None)
    assert result.next_step == "none"  # nothing executes in Shadow
    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("LOGGED_ONLY", "would_run")
    [decision] = await decisions(session_factory)
    assert (decision.would_be_outcome, decision.would_be_check) == ("RUN", 10)
    assert decision.action_code == "A01"
    assert decision.policy_version == "test-oracle"
    [seen] = gate.inputs
    assert seen["env_mode"] == "shadow"
    assert seen["allow_list"] == ["A01", "A02", "A03", "A04", "A05", "A06", "A08"]  # migration 0021
    assert seen["killswitch"] == {"on": False, "unreadable": False}
    assert decision.input == seen
    assert await timeline_types(session_factory, incident_id) == ["DETECTED", "DECISION_RECORDED"]


async def test_every_decision_has_exactly_one_audit_block_and_one_agent_run(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    gate = OracleGate()
    for seq in (1, 2, 3):
        await propose(session_factory, gate, incident_id, seq)

    assert len(await decisions(session_factory)) == 3
    assert await audit_count(session_factory, "ACTION_DECIDED") == 3
    async with session_factory() as session:
        runs = (await session.execute(select(func.count()).select_from(AgentRun))).scalar_one()
        steps = (await session.execute(select(func.count()).select_from(AgentStep))).scalar_one()
    # build_input, plan_fit (skipped here: no model is linked), policy_decision, record.
    assert (runs, steps) == (3, 12)


async def test_a_retried_decision_is_recorded_once(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    gate = OracleGate()

    first = await propose(session_factory, gate, incident_id, 1)
    retried = await propose(session_factory, gate, incident_id, 1)

    assert first == retried
    assert len(await decisions(session_factory)) == 1
    assert len(gate.inputs) == 1


async def test_kill_switch_holds_even_in_shadow_and_release_logs_it(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    gate = OracleGate()
    async with session_factory() as session:
        await session.execute(update(KillswitchState).values(on=True))
        await session.commit()

    held = await propose(session_factory, gate, incident_id, 1)
    assert (held.outcome, held.reason) == ("HOLD", "killswitch")
    assert held.wait == lifecycle.WAIT_KILLSWITCH
    assert (await load_incident(session_factory, incident_id)).status == "HELD"

    async with session_factory() as session:
        await session.execute(update(KillswitchState).values(on=False))
        await session.commit()
    released = await propose(session_factory, gate, incident_id, 2)

    assert released.outcome == "SHADOW"
    assert (await load_incident(session_factory, incident_id)).status == "LOGGED_ONLY"
    assert await timeline_types(session_factory, incident_id) == [
        "DETECTED",
        "DECISION_RECORDED",
        "HELD",
        "DECISION_RECORDED",
        "RELEASED",
    ]
    assert await audit_count(session_factory, "INCIDENT_HELD") == 1
    assert await audit_count(session_factory, "INCIDENT_RELEASED") == 1


async def test_unreadable_kill_switch_means_hold(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    gate = OracleGate()
    async with session_factory() as session:
        await session.execute(text("DELETE FROM killswitch_state"))
        await session.commit()

    result = await propose(session_factory, gate, incident_id, 1)

    assert (result.outcome, result.reason, result.wait) == (
        "HOLD",
        "killswitch_unreadable",
        lifecycle.WAIT_RETRY,
    )
    assert gate.inputs[0]["killswitch"] == {"on": True, "unreadable": True}


async def test_unreachable_gate_means_hold_and_retry(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    activities = RemediationActivities(session_factory, unreachable_gate())

    result: ProposeResult = await run_activity(
        activities.propose_action, ProposeRequest(incident_id=incident_id, decision_seq=1)
    )

    assert (result.outcome, result.reason, result.wait) == (
        "HOLD",
        "policy_unavailable",
        lifecycle.WAIT_RETRY,
    )
    assert (await load_incident(session_factory, incident_id)).outcome == "held"
    assert await audit_count(session_factory, "ACTION_DECIDED") == 1


async def test_flag_off_records_nothing(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    async with session_factory() as session:
        await session.execute(
            update(FeatureFlag).where(FeatureFlag.flag == "planning.propose").values(enabled=False)
        )
        await session.commit()
    try:
        result = await propose(session_factory, OracleGate(), incident_id, 1)
    finally:
        async with session_factory() as session:
            await session.execute(
                text(
                    "UPDATE feature_flags f SET enabled = (e.key = 'LOCAL_STACK') "
                    "FROM environments e WHERE f.environment_id = e.id "
                    "AND f.flag = 'planning.propose'"
                )
            )
            await session.commit()

    assert result.recorded is False
    assert await decisions(session_factory) == []
    assert (await load_incident(session_factory, incident_id)).status == "OPEN"


async def test_no_decision_for_a_closed_incident(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    async with session_factory() as session:
        await session.execute(
            text("UPDATE incidents SET status = 'CLOSED' WHERE id = :id").bindparams(
                id=uuid.UUID(incident_id)
            )
        )
        await session.commit()

    result = await propose(session_factory, OracleGate(), incident_id, 1)

    assert result.recorded is False


async def test_supervised_asks_for_approval_and_a_retry_says_the_same(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory)
    gate = OracleGate()

    first = await propose(session_factory, gate, incident_id, 1)
    retried = await propose(session_factory, gate, incident_id, 1)

    assert (first.outcome, first.check, first.next_step) == (
        "NEEDS_APPROVAL",
        7,
        "request_approval",
    )
    assert retried == first
    assert gate.inputs[0]["env_mode"] == "supervised"
    assert gate.inputs[0]["approval"] == {"present": False, "id": None}


def test_the_remediation_agent_cannot_call_a_product_in_phase_1() -> None:
    """No HTTP client or action-endpoint call exists in the agent's module (P1 guard)."""
    source = Path(remediation.__file__).read_text(encoding="utf-8")
    imported = {
        alias.name.split(".")[0]
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    } | {
        (node.module or "").split(".")[0]
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom)
    }
    assert not imported & {"httpx", "requests", "aiohttp", "urllib"}
    assert "/aegis/actions" not in source
