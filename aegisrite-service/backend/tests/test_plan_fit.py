"""How sure is the Planning agent that the plan fits the incident? Its model check (R-01).

Every plan carries a confidence and an explanation for the approver. In Supervised every plan
waits for a person; in Autonomous, an Admin's choice, a confident auto-tier plan runs on its own
and a doubtful one waits for a person. The check never loosens a decision; without a model the
agent proposes as before.
Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.remediation import RemediationActivities
from app.ai.gateway import LLMGateway
from app.ai.models import no_model, stand_in
from app.ai.providers import StubProvider
from app.core.config import settings
from app.models.agent import AgentStep
from app.models.decision import ActionDecision
from app.models.incident_event import IncidentEvent
from app.remediation.fit import FitFacts, check_fit, evidence_lines
from app.workflows.types import ProposeRequest, ProposeResult
from tests.fakes import OracleGate, run_activity
from tests.incident_helpers import raise_incident, set_mode

DOUBT = {
    "confidence": 0.3,
    "reasoning": "The lines show a lock timeout, not the 502 the fault is about.",
    "concerns": ["The evidence shows ORA-00054, a lock, not a BI Publisher 502"],
}
FITS = {
    "confidence": 0.914,
    "reasoning": "A 502 on STG_O2C_ORDERS, as F01 says.",
    "concerns": [],
}
FACTS = FitFacts(
    product="RITESYNC",
    rule="F01 (502 Bad Gateway on one table)",
    incident={"rule": "F01", "entity": "STG_O2C_ORDERS"},
    plan=[{"code": "A01", "preview": "Re-queue STG_O2C_ORDERS"}],
    evidence=["2026-10-19T09:00:00Z error loader: Fusion returned 502 Bad Gateway"],
    explanation=None,
)


def model(*answers: dict[str, Any]) -> LLMGateway:
    return LLMGateway(stand_in().config, provider=StubProvider(replies=list(answers)))


# --- The check (no database) ---


async def test_without_a_model_the_check_is_skipped() -> None:
    fit = await check_fit(LLMGateway(no_model("none linked")), FACTS, budget_seconds=5)
    assert (fit.checked, fit.skipped, fit.doubtful) == (False, "no_model", False)
    assert fit.to_dict() == {"checked": False, "skipped": "no_model"}


async def test_the_answer_carries_a_confidence_and_its_reasoning() -> None:
    fit = await check_fit(model(FITS), FACTS, budget_seconds=5)
    assert not fit.doubtful
    assert fit.to_dict() == {
        "checked": True,
        "confidence": 0.91,
        "verdict": "fits",
        "threshold": settings.suspected_confidence_below,
        "reasoning": FITS["reasoning"],
        "concerns": [],
        "model": fit.model,
    }


async def test_a_confidence_below_the_bar_is_doubtful() -> None:
    fit = await check_fit(model(DOUBT), FACTS, budget_seconds=5)
    assert fit.doubtful and fit.to_dict()["verdict"] == "doubtful"

    at_the_bar = {**FITS, "confidence": settings.suspected_confidence_below}
    assert not (await check_fit(model(at_the_bar), FACTS, budget_seconds=5)).doubtful


async def test_a_doubtful_answer_must_name_its_concerns() -> None:
    fit = await check_fit(model({**DOUBT, "concerns": []}, DOUBT), FACTS, budget_seconds=5)
    assert fit.doubtful and fit.concerns == DOUBT["concerns"]

    unusable = await check_fit(
        model({**DOUBT, "concerns": []}, {**DOUBT, "concerns": []}), FACTS, budget_seconds=5
    )
    assert (unusable.checked, unusable.skipped) == (False, "invalid")


async def test_the_evidence_goes_as_quoted_data() -> None:
    provider = StubProvider(replies=[FITS])
    await check_fit(LLMGateway(stand_in().config, provider=provider), FACTS, budget_seconds=5)
    [request] = provider.requests
    quoted = [m["content"] for m in request.messages if "<<<DATA" in m["content"]]
    assert any("the incident's evidence lines" in m and "502 Bad Gateway" in m for m in quoted)


def test_evidence_lines_read_the_diagnostic_pack() -> None:
    pack = {"evidence": [{"time": "t1", "level": "error", "component": "loader", "line": "boom"}]}
    assert evidence_lines(pack) == ["t1 error loader: boom"]
    assert evidence_lines(None) == []


# --- In the proposal (PostgreSQL) ---


async def propose(
    session_factory: async_sessionmaker[AsyncSession], llm: LLMGateway, incident_id: str
) -> ProposeResult:
    activities = RemediationActivities(session_factory, OracleGate().gate, llm=llm)
    result: ProposeResult = await run_activity(
        activities.propose_action, ProposeRequest(incident_id=incident_id, decision_seq=1)
    )
    return result


async def test_a_doubtful_plan_waits_for_a_person_with_the_concerns(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    # F01 is an auto-tier fault: in Autonomous it would run on its own.
    await set_mode(session_factory, "LOCAL_STACK", "autonomous")
    incident_id, _ = await raise_incident(session_factory)

    result = await propose(session_factory, model(DOUBT), incident_id)

    assert (result.outcome, result.check, result.reason) == (
        "NEEDS_APPROVAL",
        8,
        "approval_required",
    )
    async with session_factory() as session:
        decision = (await session.execute(select(ActionDecision))).scalar_one()
        recorded: dict[str, Any] = (
            await session.execute(
                select(IncidentEvent.data).where(IncidentEvent.type == "DECISION_RECORDED")
            )
        ).scalar_one()
        steps = (await session.execute(select(AgentStep.step_type).order_by(AgentStep.seq))).all()
    assert decision.fit is not None and decision.fit["verdict"] == "doubtful"
    assert (decision.fit["confidence"], decision.fit["concerns"]) == (0.3, DOUBT["concerns"])
    assert recorded["fit"]["verdict"] == "doubtful"
    assert [s[0] for s in steps] == ["build_input", "plan_fit", "policy_decision", "record"]


async def test_in_autonomous_a_confident_plan_runs_without_approval(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "autonomous")
    incident_id, _ = await raise_incident(session_factory)

    result = await propose(session_factory, model(FITS), incident_id)

    assert (result.outcome, result.check) == ("RUN", 10)


async def test_in_supervised_a_confident_plan_still_waits_with_its_confidence(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await raise_incident(session_factory)

    result = await propose(session_factory, model(FITS), incident_id)

    assert (result.outcome, result.check, result.reason) == (
        "NEEDS_APPROVAL",
        7,
        "supervised_auto_tier",
    )
    async with session_factory() as session:
        decision = (await session.execute(select(ActionDecision))).scalar_one()
    assert decision.fit is not None
    assert (decision.fit["verdict"], decision.fit["confidence"]) == ("fits", 0.91)
    assert decision.fit["reasoning"] == FITS["reasoning"]


async def test_without_a_model_the_agent_proposes_as_it_always_has(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "autonomous")
    incident_id, _ = await raise_incident(session_factory)

    result = await propose(session_factory, LLMGateway(no_model("none linked")), incident_id)

    assert (result.outcome, result.check) == ("RUN", 10)
    async with session_factory() as session:
        decision = (await session.execute(select(ActionDecision))).scalar_one()
    assert decision.fit == {"checked": False, "skipped": "no_model"}
    assert datetime.now(UTC) >= decision.evaluated_at
