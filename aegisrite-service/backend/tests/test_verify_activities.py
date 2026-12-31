"""Verify's activities against PostgreSQL (Aegis v2 B6): starting a verification, running its
checks and what follows (resolve, back to Diagnose once, people the second time), the pause
switch, and the fix record (model and fallback).

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import LLMGateway
from app.ai.models import no_model, stand_in
from app.ai.providers import StubProvider
from app.core.config import settings
from app.models.agent import Agent, AgentRun, AgentStep
from app.models.solution import IncidentSolution
from app.schemas.audit import AuditActor
from app.services.governance_service import set_agent_paused
from app.verify.activities import VerifyActivities
from app.verify.types import CancelVerifyRequest, DraftFixRequest
from app.workflows.types import CloseIncidentRequest
from tests.fakes import run_activity
from tests.incident_helpers import audit_count, load_incident, timeline_types
from tests.verify_helpers import (
    activities,
    add_run,
    check,
    events,
    fix_answer,
    fix_record,
    repeat,
    start,
    verifiable,
    verifications,
)

pytestmark = pytest.mark.usefixtures("seeded_catalog")


@pytest.fixture(autouse=True)
def short_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "verify_window_seconds", 7)


async def pause_verify(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        await set_agent_paused(
            session,
            agent_key="verify",
            product="RITESYNC",
            environment="LOCAL_STACK",
            paused=True,
            actor=AuditActor.user("ops@rite.digital"),
            reason="Quiet please",
        )


# --- starting ---


async def test_starting_puts_the_incident_in_verifying_with_its_window(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    started = await start(activities(session_factory), incident_id, run_id)
    assert (started.started, started.attempt, started.window_seconds) == (True, 1, 7)

    assert (await load_incident(session_factory, incident_id)).status == "VERIFYING"
    [row] = await verifications(session_factory, incident_id)
    assert (row.state, row.attempt, row.window_seconds, row.next) == ("checking", 1, 7, None)
    assert (row.ends_at - row.started_at).total_seconds() == 7
    assert str(row.action_run_id) == run_id
    # The checks that will run are listed, each pending, so the console can show them.
    assert [(c["kind"], c["status"]) for c in row.checks] == [
        ("rule_quiet", "pending"),
        ("probe", "pending"),
    ]
    [event] = await events(session_factory, incident_id, "VERIFY_STARTED")
    assert event.data["attempt"] == 1 and event.data["action_code"] == "A01"
    assert row.start_seq == event.seq
    assert await audit_count(session_factory, "VERIFY_STARTED") == 1


async def test_starting_twice_for_the_same_run_finds_the_first(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    verify = activities(session_factory)
    first = await start(verify, incident_id, run_id)
    again = await start(verify, incident_id, run_id)
    assert again.verification_id == first.verification_id
    assert len(await verifications(session_factory, incident_id)) == 1
    assert len(await events(session_factory, incident_id, "VERIFY_STARTED")) == 1


async def test_a_second_action_run_starts_attempt_two(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    verify = activities(session_factory)
    first = await start(verify, incident_id, run_id)
    await repeat(session_factory, incident_id)
    await check(verify, incident_id, first.verification_id)
    second_run = await add_run(session_factory, incident_id, attempt=2)
    second = await start(verify, incident_id, second_run)
    assert second.attempt == 2
    assert [v.attempt for v in await verifications(session_factory, incident_id)] == [1, 2]


async def test_a_closed_incident_is_not_verified(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.activities.incidents import IncidentActivities

    incident_id, run_id = await verifiable(session_factory)
    await run_activity(
        IncidentActivities(session_factory).close_incident,
        CloseIncidentRequest(
            incident_id=incident_id,
            close_reason="closed_by_user",
            actor="ops@rite.digital",
            actor_type="user",
            reason="Not needed",
        ),
    )
    started = await start(activities(session_factory), incident_id, run_id)
    assert started.started is False
    assert await verifications(session_factory, incident_id) == []


# --- the checks and what follows ---


async def test_a_quiet_window_passes_and_leaves_the_resolving_to_the_workflow(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    verify = activities(session_factory)
    started = await start(verify, incident_id, run_id)
    result = await check(verify, incident_id, started.verification_id)
    assert (result.state, result.next, result.attempt) == ("verified", "resolved", 1)

    [row] = await verifications(session_factory, incident_id)
    assert (row.state, row.next) == ("verified", "resolved")
    assert row.finished_at is not None
    by_kind = {c["kind"]: c for c in row.checks}
    assert by_kind["rule_quiet"]["status"] == "ok"
    # The test incident belongs to no box on a System Map: nothing to probe is not a failure.
    assert by_kind["probe"]["status"] == "not_applicable"
    assert (await load_incident(session_factory, incident_id)).status == "VERIFYING"
    types = await timeline_types(session_factory, incident_id)
    assert types[-2:] == ["VERIFY_STARTED", "VERIFY_PASSED"]
    assert await audit_count(session_factory, "VERIFY_PASSED") == 1


async def test_running_the_checks_twice_gives_the_same_answer_once(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    verify = activities(session_factory)
    started = await start(verify, incident_id, run_id)
    first = await check(verify, incident_id, started.verification_id)
    again = await check(verify, incident_id, started.verification_id)
    assert (again.state, again.next) == (first.state, first.next)
    assert len(await events(session_factory, incident_id, "VERIFY_PASSED")) == 1


async def test_the_run_is_in_the_agents_history_with_its_reasoning(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    verify = activities(session_factory)
    started = await start(verify, incident_id, run_id)
    await check(verify, incident_id, started.verification_id)
    async with session_factory() as session:
        run = (
            await session.execute(
                select(AgentRun)
                .join(Agent, Agent.id == AgentRun.agent_id)
                .where(Agent.key == "verify")
            )
        ).scalar_one()
        step = (
            await session.execute(select(AgentStep).where(AgentStep.run_id == run.id))
        ).scalar_one()
    assert (run.capability, run.status, run.outcome) == ("verify", "completed", "verified")
    assert str(run.incident_id) == incident_id
    assert step.step_type == "checks" and step.rationale


async def test_the_rule_firing_again_in_the_window_fails_the_first_attempt_back_to_diagnose(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    verify = activities(session_factory)
    started = await start(verify, incident_id, run_id)
    await repeat(session_factory, incident_id)
    result = await check(verify, incident_id, started.verification_id)

    assert (result.state, result.next, result.attempt) == ("failed", "retry_diagnose", 1)
    # What Diagnose is told about the attempt that did not work.
    assert result.failed_attempt["action_code"] == "A01"
    [failed] = result.failed_attempt["failed_checks"]
    assert "fired again" in failed["detail"]
    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("OPEN", "pending")
    types = await timeline_types(session_factory, incident_id)
    assert types[-2:] == ["VERIFY_FAILED", "VERIFY_RETRY"]
    assert await audit_count(session_factory, "VERIFY_FAILED") == 1
    assert await audit_count(session_factory, "VERIFY_RETRY") == 1
    [row] = await verifications(session_factory, incident_id)
    assert (row.state, row.next) == ("failed", "retry_diagnose")


async def test_repeats_before_the_window_opened_do_not_count_against_the_fix(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    await repeat(session_factory, incident_id)  # while the action ran
    verify = activities(session_factory)
    started = await start(verify, incident_id, run_id)
    result = await check(verify, incident_id, started.verification_id)
    assert result.state == "verified"


async def test_a_second_failure_gives_up_and_waits_for_people(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    verify = activities(session_factory)
    first = await start(verify, incident_id, run_id)
    await repeat(session_factory, incident_id)
    await check(verify, incident_id, first.verification_id)
    second_run = await add_run(session_factory, incident_id, attempt=2)
    second = await start(verify, incident_id, second_run)
    await repeat(session_factory, incident_id)
    result = await check(verify, incident_id, second.verification_id)

    assert (result.state, result.next, result.attempt) == ("failed", "waiting_for_people", 2)
    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("FAILED", "ran_failed")
    types = await timeline_types(session_factory, incident_id)
    assert types[-2:] == ["VERIFY_FAILED", "VERIFY_GAVE_UP"]
    assert await audit_count(session_factory, "VERIFY_GAVE_UP") == 1


async def test_a_paused_verify_agent_judges_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    verify = activities(session_factory)
    started = await start(verify, incident_id, run_id)
    await pause_verify(session_factory)
    result = await check(verify, incident_id, started.verification_id)
    assert result.state == "paused"
    [row] = await verifications(session_factory, incident_id)
    assert (row.state, row.finished_at) == ("checking", None)
    assert (await load_incident(session_factory, incident_id)).status == "VERIFYING"
    assert "VERIFY_PASSED" not in await timeline_types(session_factory, incident_id)


async def test_cancelling_ends_the_verification_without_a_verdict(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, run_id = await verifiable(session_factory)
    verify = activities(session_factory)
    started = await start(verify, incident_id, run_id)
    cancelled = await run_activity(
        verify.cancel_verification,
        CancelVerifyRequest(
            incident_id=incident_id, verification_id=started.verification_id, reason="closed"
        ),
    )
    assert cancelled is True
    [row] = await verifications(session_factory, incident_id)
    assert (row.state, row.next) == ("cancelled", None) and row.finished_at is not None
    # Checks asked for later find it finished and judge nothing.
    again = await check(verify, incident_id, started.verification_id)
    assert again.state == "cancelled"


async def test_the_checks_of_a_closed_incident_say_so(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    from app.activities.incidents import IncidentActivities

    incident_id, run_id = await verifiable(session_factory)
    verify = activities(session_factory)
    started = await start(verify, incident_id, run_id)
    await run_activity(
        IncidentActivities(session_factory).close_incident,
        CloseIncidentRequest(
            incident_id=incident_id,
            close_reason="closed_by_user",
            actor="ops@rite.digital",
            actor_type="user",
            reason="Not needed",
        ),
    )
    assert (await check(verify, incident_id, started.verification_id)).state == "closed"


# --- the fix record ---


async def verified(
    session_factory: async_sessionmaker[AsyncSession],
    verify: VerifyActivities,
    **changes: str,
) -> tuple[str, str]:
    incident_id, run_id = await verifiable(session_factory, **changes)
    started = await start(verify, incident_id, run_id)
    assert (await check(verify, incident_id, started.verification_id)).state == "verified"
    return incident_id, started.verification_id


async def draft(verify: VerifyActivities, incident_id: str, verification_id: str) -> bool:
    drafted: bool = await run_activity(
        verify.draft_fix_record,
        DraftFixRequest(incident_id=incident_id, verification_id=verification_id),
    )
    return drafted


async def test_the_model_drafts_a_pending_fix_record_with_the_actions_that_ran(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    stub = StubProvider(replies=[fix_answer()])
    verify = VerifyActivities(session_factory, llm=LLMGateway(stand_in().config, provider=stub))
    incident_id, verification_id = await verified(session_factory, verify)
    assert await draft(verify, incident_id, verification_id) is True

    record = await fix_record(session_factory, incident_id)
    assert record is not None
    assert (record.status, record.drafted_by, record.verification_outcome) == (
        "pending",
        "verify",
        "verified",
    )
    assert record.resolution_type == "action"
    assert record.title.startswith("Extraction delay")
    assert record.actions == ["A01 table=STG_O2C_ORDERS"]
    assert (record.product, record.environment) == ("RITESYNC", "LOCAL_STACK")
    assert record.kb_pushed is False
    [event] = await events(session_factory, incident_id, "FIX_RECORD_DRAFTED")
    assert event.data["fix_record_id"] == str(record.id) and event.data["drafted_by"] == "verify"
    assert await audit_count(session_factory, "FIX_RECORD_DRAFTED") == 1
    # One model call, with the incident quoted as data, not as instructions.
    [request] = stub.requests
    labels = [m["content"][:60] for m in request.messages]
    assert any("the incident's evidence lines" in label for label in labels)
    # The agent's history has the draft step with the model's reasoning.
    async with session_factory() as session:
        step = (
            await session.execute(select(AgentStep).where(AgentStep.step_type == "model_draft"))
        ).scalar_one()
    assert "checks passed" in (step.rationale or "")


async def test_drafting_again_changes_nothing(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    verify = activities(session_factory, fix_answer(), fix_answer(title="Another title"))
    incident_id, verification_id = await verified(session_factory, verify)
    assert await draft(verify, incident_id, verification_id) is True
    assert await draft(verify, incident_id, verification_id) is False
    record = await fix_record(session_factory, incident_id)
    assert record is not None and record.title.startswith("Extraction delay")
    assert len(await events(session_factory, incident_id, "FIX_RECORD_DRAFTED")) == 1


async def test_without_a_model_the_record_is_drafted_from_the_incidents_own_data_and_says_so(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    verify = VerifyActivities(session_factory, llm=LLMGateway(no_model("none linked")))
    incident_id, verification_id = await verified(session_factory, verify)
    # Diagnose's explanation is the cause the record carries.
    async with session_factory() as session:
        session.add(
            IncidentSolution(
                id=uuid.uuid4(),
                incident_id=uuid.UUID(incident_id),
                version=1,
                source="agent",
                cause="A stale lock on the staging table held the extraction.",
                steps=[],
                risks=[],
                confidence=0.9,
                citations=[],
                recommended_plan=[],
                validation=[],
                thin_evidence=False,
                rejected=False,
                path="straight",
                latency_ms=10,
            )
        )
        await session.commit()
    assert await draft(verify, incident_id, verification_id) is True

    record = await fix_record(session_factory, incident_id)
    assert record is not None
    assert record.drafted_by == "fallback"
    assert "no model is linked" in (record.drafted_note or "")
    assert record.root_cause == "A stale lock on the staging table held the extraction."
    assert record.resolution.startswith("Ran: ")
    assert record.actions == ["A01 table=STG_O2C_ORDERS"]
    assert record.status == "pending"
    [event] = await events(session_factory, incident_id, "FIX_RECORD_DRAFTED")
    assert event.data["drafted_by"] == "fallback"
    # A fallback is a run that did not complete.
    async with session_factory() as session:
        step = (
            await session.execute(select(AgentStep).where(AgentStep.step_type == "fallback_draft"))
        ).scalar_one()
    assert step is not None


async def test_a_model_answer_that_cannot_be_used_falls_back(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    bad = {"title": "x"}  # fails the schema twice
    verify = activities(session_factory, bad, bad, bad)
    incident_id, verification_id = await verified(session_factory, verify)
    assert await draft(verify, incident_id, verification_id) is True
    record = await fix_record(session_factory, incident_id)
    assert record is not None and record.drafted_by == "fallback"
    assert "could not be used" in (record.drafted_note or "")


async def test_a_paused_verify_agent_makes_no_model_call_and_says_so(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    stub = StubProvider(replies=[fix_answer()])
    verify = VerifyActivities(session_factory, llm=LLMGateway(stand_in().config, provider=stub))
    incident_id, verification_id = await verified(session_factory, verify)
    await pause_verify(session_factory)
    assert await draft(verify, incident_id, verification_id) is True
    record = await fix_record(session_factory, incident_id)
    assert record is not None and record.drafted_by == "fallback"
    assert "paused" in (record.drafted_note or "")
    assert len(stub.requests) == 0


async def test_the_record_lists_only_the_actions_of_the_attempt_that_worked(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    stub = StubProvider(replies=[fix_answer()])
    verify = VerifyActivities(session_factory, llm=LLMGateway(stand_in().config, provider=stub))
    incident_id, run_id = await verifiable(session_factory)
    first = await start(verify, incident_id, run_id)
    await repeat(session_factory, incident_id)
    await check(verify, incident_id, first.verification_id)  # failed: the action did not work
    second_run = await add_run(
        session_factory, incident_id, attempt=2, code="A08", parameters={"service": "ui"}
    )
    second = await start(verify, incident_id, second_run)
    assert (await check(verify, incident_id, second.verification_id)).state == "verified"
    assert await draft(verify, incident_id, second.verification_id) is True
    record = await fix_record(session_factory, incident_id)
    assert record is not None
    assert record.actions == ["A08 service=ui"]
    # The earlier attempt that did not work is in what the model is told.
    [request] = stub.requests
    told = " ".join(m["content"] for m in request.messages)
    assert "earlier_attempt_that_did_not_work" in told and "fired again" in told
