"""The Audit agent's hourly check of the audit ledger's hash chain (19 Oct as the Oversight
agent's; moved to Audit in Aegis v2 B1b): the Security page's Coverage in every environment, and
on a break a critical finding and a U01 incident.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

from datetime import UTC, datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.agent import Agent, AgentControl, AgentRun, AgentStep
from app.models.product import Environment
from app.models.security import SecurityCheck, SecurityFinding
from app.oversight.activities import AUDIT_ACTOR, AUDIT_AGENT, AuditActivities
from app.repositories.agent_repo import PLANNED_AGENTS
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.security.detections import AUDIT_CHAIN, DETECTIONS
from app.workflows.heartbeat import HEARTBEAT_AGENTS
from tests.fakes import RecordingStarter, run_activity

NOW = datetime(2026, 10, 19, 20, 0, tzinfo=UTC)


# --- No database ---


def test_it_beats_with_the_agents_and_shows_on_the_coverage_tab() -> None:
    assert AUDIT_AGENT == "audit" and AUDIT_ACTOR.name == "system:aegis-audit"
    assert AUDIT_AGENT in HEARTBEAT_AGENTS and "assistant" in HEARTBEAT_AGENTS
    # Oversight (B7) and Verify (B6) are live, so both beat; only Coding is still planned.
    assert "oversight" in HEARTBEAT_AGENTS and "verify" in HEARTBEAT_AGENTS
    assert sorted(PLANNED_AGENTS) == ["coding"]
    assert DETECTIONS[AUDIT_CHAIN][1].startswith("The Audit agent")
    assert DETECTIONS[AUDIT_CHAIN][0] == "Audit ledger chain"


# --- Against PostgreSQL ---


async def _ledger(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        repo = AuditRepository(session)
        for n in range(3):
            await repo.append_block(
                "TEST_EVENT", {"n": n}, actor=AuditActor.system("tests"), reason="A block"
            )
        await session.commit()


async def _break(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        # The ledger refuses UPDATE (migration 0009); only the disposable test database sets
        # its triggers aside, as the per-test reset does.
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        await session.execute(
            text(
                "UPDATE audit_blocks SET payload = CAST('{\"n\": 99}' AS jsonb) "
                "WHERE sequence_number = 1"
            )
        )
        await session.commit()


async def _audit_run(
    session_factory: async_sessionmaker[AsyncSession],
) -> tuple[AgentRun, list[AgentStep]]:
    async with session_factory() as session:
        run = (
            await session.execute(
                select(AgentRun)
                .join(Agent, Agent.id == AgentRun.agent_id)
                .where(Agent.key == "audit")
            )
        ).scalar_one()
        steps = (
            (await session.execute(select(AgentStep).where(AgentStep.run_id == run.id)))
            .scalars()
            .all()
        )
    return run, list(steps)


async def _environments(session_factory: async_sessionmaker[AsyncSession]) -> int:
    async with session_factory() as session:
        return len((await session.execute(select(Environment))).scalars().all())


async def test_an_intact_ledger_is_recorded_in_every_environment(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await _ledger(session_factory)
    starter = RecordingStarter()
    audit = AuditActivities(session_factory, starter=starter, now=lambda: NOW)

    assert await run_activity(audit.verify_audit_chain) is True

    async with session_factory() as session:
        checks = (
            (
                await session.execute(
                    select(SecurityCheck).where(SecurityCheck.detection == AUDIT_CHAIN)
                )
            )
            .scalars()
            .all()
        )
        findings = (await session.execute(select(SecurityFinding))).scalars().all()
    assert len(checks) == await _environments(session_factory) > 0
    assert all(c.state == "running" and "the chain is intact" in c.detail for c in checks)
    assert findings == [] and starter.calls == []
    # The check is one run of the Audit agent (it belongs to no application), so the Agents page
    # counts it; the finding in words is the step's reasoning.
    run, steps = await _audit_run(session_factory)
    assert (run.product, run.environment, run.status, run.outcome) == (
        "ALL",
        "ALL",
        "completed",
        "intact",
    )
    assert (run.capability, run.trigger) == ("verify_audit_chain", "schedule")
    assert [s.step_type for s in steps] == ["verify_chain"]
    assert steps[0].rationale


async def test_a_broken_chain_opens_a_critical_finding_and_an_incident(
    session_factory: async_sessionmaker[AsyncSession],
    # The incident is a U01, which every application has from its registration; the per-test
    # reset empties the catalog, so it is loaded here.
    seeded_catalog: None,
) -> None:
    await _ledger(session_factory)
    await _break(session_factory)
    starter = RecordingStarter()
    audit = AuditActivities(session_factory, starter=starter, now=lambda: NOW)

    assert await run_activity(audit.verify_audit_chain) is False

    environments = await _environments(session_factory)
    async with session_factory() as session:
        findings = (
            (
                await session.execute(
                    select(SecurityFinding).where(SecurityFinding.detection == AUDIT_CHAIN)
                )
            )
            .scalars()
            .all()
        )
    assert len(findings) == environments
    assert {(f.severity, f.status, f.title) for f in findings} == {
        ("critical", "open", "The audit ledger's hash chain is broken")
    }
    assert len(starter.calls) == environments
    run, steps = await _audit_run(session_factory)
    assert (run.status, run.outcome) == ("completed", "broken")
    assert steps[0].rationale and "tamper" in steps[0].rationale.lower()
    detection = starter.calls[0][2]
    assert (detection.rule, detection.entity, detection.priority) == (
        "U01",
        "AUDIT_LEDGER",
        "CRITICAL",
    )

    # The next check updates the open findings rather than adding more.
    await run_activity(audit.verify_audit_chain)
    async with session_factory() as session:
        again = (
            (
                await session.execute(
                    select(SecurityFinding).where(SecurityFinding.detection == AUDIT_CHAIN)
                )
            )
            .scalars()
            .all()
        )
    assert len(again) == environments


async def test_pausing_the_audit_agent_skips_the_check_and_says_so(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await _ledger(session_factory)
    await _break(session_factory)
    async with session_factory() as session:
        agent = (await session.execute(select(Agent).where(Agent.key == AUDIT_AGENT))).scalar_one()
        session.add(
            AgentControl(
                agent_id=agent.id,
                paused=True,
                forced_shadow=False,
                allow_list=[],
                limits={},
                updated_by="tests",
            )
        )
        await session.commit()
    starter = RecordingStarter()
    audit = AuditActivities(session_factory, starter=starter, now=lambda: NOW)

    # The chain is broken, and the check still says so, but nothing is raised where it is paused.
    assert await run_activity(audit.verify_audit_chain) is False

    async with session_factory() as session:
        checks = (
            (
                await session.execute(
                    select(SecurityCheck).where(SecurityCheck.detection == AUDIT_CHAIN)
                )
            )
            .scalars()
            .all()
        )
        findings = (await session.execute(select(SecurityFinding))).scalars().all()
    assert len(checks) == await _environments(session_factory) > 0
    assert {c.state for c in checks} == {"not_checked"}
    assert all("paused" in c.detail for c in checks)
    assert findings == [] and starter.calls == []
    async with session_factory() as session:  # paused everywhere: the agent did not run
        assert (await session.execute(select(AgentRun))).first() is None
