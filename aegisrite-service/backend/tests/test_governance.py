"""The kill switch, agent pause and environment modes against PostgreSQL (story 05, 07)."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import AppError
from app.models.product import Environment
from app.schemas.audit import AuditActor
from app.services import incident_control
from app.services.governance_service import set_environment_mode
from app.workflows import lifecycle
from tests.fakes import OracleGate
from tests.helpers import auth_headers
from tests.incident_helpers import audit_count, execute_sql, raise_incident
from tests.test_remediation_agent import propose

ADMIN = AuditActor.user("admin@aegis.test")


@pytest.fixture
def signals(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """Signals sent to incident workflows, in order, instead of reaching Core."""
    sent: list[tuple[str, str]] = []

    class Handle:
        def __init__(self, workflow_id: str) -> None:
            self.workflow_id = workflow_id

        async def signal(self, name: str, arg: Any = None) -> None:
            sent.append((self.workflow_id, name))

    class Client:
        def get_workflow_handle(self, workflow_id: str) -> Handle:
            return Handle(workflow_id)

    async def fake_client() -> Client:
        return Client()

    monkeypatch.setattr(incident_control, "get_core_client", fake_client)
    return sent


async def hold(
    session_factory: async_sessionmaker[AsyncSession], entity: str, *, priority: str, workflow: str
) -> None:
    incident_id, _ = await raise_incident(session_factory, entity=entity)
    await execute_sql(
        session_factory,
        "UPDATE incidents SET status = 'HELD', priority = :priority, workflow_id = :workflow "
        "WHERE id = CAST(:id AS uuid)",
        priority=priority,
        workflow=workflow,
        id=incident_id,
    )


async def test_kill_switch_on_and_off_from_the_console(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    signals: list[tuple[str, str]],
) -> None:
    await hold(session_factory, "STG_LOW", priority="LOW", workflow="incident:low")
    await hold(session_factory, "STG_CRITICAL", priority="CRITICAL", workflow="incident:critical")

    on = await db_client.post(
        "/api/v1/killswitch:activate",
        json={"reason": "Unexpected re-queues"},
        headers=await auth_headers(db_client, "SecOps"),
    )
    assert on.status_code == 200, on.text
    assert on.json()["data"]["on"] is True
    again = await db_client.post(
        "/api/v1/killswitch:activate",
        json={"reason": "Again"},
        headers=await auth_headers(db_client, "Operator"),
    )
    assert (again.status_code, again.json()["error"]["code"]) == (409, "KILLSWITCH_ALREADY_ON")

    off = await db_client.post(
        "/api/v1/killswitch:release",
        json={"reason": "Root cause found"},
        headers=await auth_headers(db_client, "Admin"),
    )
    assert off.status_code == 200, off.text
    assert off.json()["data"]["incidents_signalled"] == 2
    # Highest priority first (BR-GOV-04).
    assert signals == [
        ("incident:critical", lifecycle.WAIT_KILLSWITCH),
        ("incident:low", lifecycle.WAIT_KILLSWITCH),
    ]
    assert await audit_count(session_factory, "KILLSWITCH_ACTIVATED") == 1
    assert await audit_count(session_factory, "KILLSWITCH_RELEASED") == 1


async def test_pausing_holds_proposals_in_that_scope_only(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    signals: list[tuple[str, str]],
) -> None:
    paused = await db_client.post(
        "/api/v1/agents/planning:pause",
        json={"product": "ritesync", "environment": "local_stack", "reason": "Investigating"},
        headers=await auth_headers(db_client, "OnCall"),
    )
    assert paused.status_code == 200, paused.text
    control = paused.json()["data"]["control"]
    assert (control["product"], control["environment"], control["paused"]) == (
        "RITESYNC",
        "LOCAL_STACK",
        True,
    )
    # A new scope keeps what the agent may run there.
    assert control["allow_list"] == ["A01", "A02", "A03", "A04", "A05", "A06", "A08"]

    incident_id, _ = await raise_incident(session_factory)
    held = await propose(session_factory, OracleGate(), incident_id, 1)
    assert (held.outcome, held.reason, held.wait) == ("HOLD", "agent_paused", "agent_resumed")

    twice = await db_client.post(
        "/api/v1/agents/planning:pause",
        json={"product": "RITESYNC", "environment": "LOCAL_STACK", "reason": "Again"},
        headers=await auth_headers(db_client, "Operator"),
    )
    assert (twice.status_code, twice.json()["error"]["code"]) == (409, "ALREADY_PAUSED")

    controls = (
        await db_client.get(
            "/api/v1/agents/planning/controls", headers=await auth_headers(db_client, "SecOps")
        )
    ).json()["data"]
    assert {(c["product"], c["environment"], c["paused"]) for c in controls} == {
        ("RITESYNC", None, False),
        ("RITESYNC", "LOCAL_STACK", True),
    }

    resumed = await db_client.post(
        "/api/v1/agents/planning:resume",
        json={"product": "RITESYNC", "environment": "LOCAL_STACK", "reason": "All clear"},
        headers=await auth_headers(db_client, "Admin"),
    )
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["data"]["incidents_signalled"] == 1
    # raise_incident records its incidents as workflow "incident:test".
    assert signals == [("incident:test", lifecycle.WAIT_AGENT)]
    released = await propose(session_factory, OracleGate(), incident_id, 2)
    assert released.outcome == "SHADOW"
    assert await audit_count(session_factory, "AGENT_PAUSED") == 1
    assert await audit_count(session_factory, "AGENT_RESUMED") == 1


async def test_resuming_an_agent_that_isnt_paused_is_refused(
    db_client: AsyncClient, seeded_catalog: None
) -> None:
    resp = await db_client.post(
        "/api/v1/agents/planning:resume",
        json={"reason": "Nothing to resume"},
        headers=await auth_headers(db_client, "Admin"),
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (409, "NOT_PAUSED")


async def test_an_unknown_scope_is_refused(db_client: AsyncClient) -> None:
    resp = await db_client.post(
        "/api/v1/agents/planning:pause",
        json={"product": "RITESYNC", "environment": "NOWHERE", "reason": "Typo"},
        headers=await auth_headers(db_client, "Operator"),
    )
    assert (resp.status_code, resp.json()["error"]["code"]) == (404, "ENVIRONMENT_NOT_FOUND")


async def test_set_mode_moves_an_environment_within_the_rules(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        previous = await set_environment_mode(
            session,
            product="RITESYNC",
            environment="LOCAL_STACK",
            mode="supervised",
            actor=ADMIN,
            reason="Approve before running",
        )
    assert previous == "shadow"
    async with session_factory() as session:
        mode = (
            await session.execute(select(Environment.mode).where(Environment.key == "LOCAL_STACK"))
        ).scalar_one()
    assert mode == "supervised"
    assert await audit_count(session_factory, "ENVIRONMENT_MODE_CHANGED") == 1

    for environment, mode, code in (
        ("LOCAL_STACK", "autonomous", "NO_ACTION_ENDPOINT"),
        ("LOCAL_STACK", "supervised", "ENVIRONMENT_UNCHANGED"),
        ("LOCAL_STACK", "reckless", "MODE_NOT_ALLOWED"),
    ):
        async with session_factory() as session:
            with pytest.raises(AppError) as refused:
                await set_environment_mode(
                    session,
                    product="RITESYNC",
                    environment=environment,
                    mode=mode,
                    actor=ADMIN,
                    reason="Should be refused",
                )
        assert refused.value.code == code
    assert await audit_count(session_factory, "ENVIRONMENT_MODE_CHANGED") == 1
