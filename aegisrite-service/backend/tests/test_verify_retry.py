"""After Verify's first failure (Aegis v2 B6): what Diagnose is told, and that Planning can propose
again for the reopened incident. Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.solution import activities as solution_activities
from app.solution.context import gather_context
from app.solution.draft import (
    FAILED_ATTEMPT_LABEL,
    build_chat_messages,
    build_explain_messages,
    build_messages,
    build_step_messages,
    previous_line,
)
from app.solution.types import SolutionRequest
from app.workflows import lifecycle
from tests.fakes import run_activity
from tests.incident_helpers import load_incident, raise_incident, set_mode
from tests.test_planning_flow import model, propose, provider, reply
from tests.test_solution_activity import activities as solver_activities
from tests.test_solution_activity import solutions
from tests.verify_helpers import activities, add_run, check, repeat, start

pytestmark = pytest.mark.usefixtures("seeded_catalog")

FAILED = {
    "attempt": 1,
    "action_code": "A01",
    "window_seconds": 600,
    "failed_checks": [
        {"name": "Rule F01 stayed quiet on STG_O2C_ORDERS", "detail": "fired again twice"}
    ],
}


async def failed_once(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[str, dict[str, Any]]:
    """An incident whose first fix did not hold: Verify's result, as the workflow gets it."""
    incident_id, _ = await raise_incident(factory)
    run_id = await add_run(factory, incident_id)
    verify = activities(factory)
    started = await start(verify, incident_id, run_id)
    await repeat(factory, incident_id)
    result = await check(verify, incident_id, started.verification_id)
    assert result.next == "retry_diagnose"
    return incident_id, result.failed_attempt


def texts(messages: list[Any]) -> str:
    return "\n".join(m.content for m in messages)


async def test_diagnose_is_told_the_attempt_that_did_not_work_in_every_prompt(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    solver = solver_activities(session_factory)
    fresh = await gather_context(session_factory, solver.knowledge, uuid.UUID(incident_id))
    again = await gather_context(session_factory, solver.knowledge, uuid.UUID(incident_id), FAILED)
    assert fresh is not None and again is not None

    # The first diagnosis knows nothing of a failed fix.
    assert "previous_fix_did_not_work" not in fresh.facts() and previous_line(fresh) == ""
    assert FAILED_ATTEMPT_LABEL not in texts(build_step_messages(fresh, [], 3))

    assert again.failed_attempt == FAILED
    assert again.facts()["previous_fix_did_not_work"] is True
    assert "do not recommend the same fix again" in previous_line(again)
    for messages in (
        build_step_messages(again, [], 3),
        build_explain_messages(again, []),
        build_messages(again),
        build_chat_messages(again, [], [], None),
    ):
        data = [m for m in messages if m.data_label == FAILED_ATTEMPT_LABEL]
        # What Verify found comes from the product, so it is quoted data, never instructions.
        assert len(data) == 1 and data[0].role == "user"
        assert "action A01 ran" in data[0].content and "fired again twice" in data[0].content
    assert "do not recommend the same fix again" in texts(build_messages(again))


async def test_the_solution_step_carries_the_failed_attempt_into_its_context(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    incident_id, failed = await failed_once(session_factory)
    seen: list[dict[str, Any] | None] = []

    async def spy(*args: Any, **kwargs: Any) -> Any:
        # (session_factory, knowledge, incident_id, failed_attempt)
        seen.append(args[3] if len(args) > 3 else kwargs.get("failed_attempt"))
        return await real(*args, **kwargs)

    real = gather_context
    monkeypatch.setattr(solution_activities, "gather_context", spy)

    outcome = await run_activity(
        solver_activities(session_factory).draft_solution,
        SolutionRequest(incident_id=incident_id, trigger="verify_retry", failed_attempt=failed),
    )

    assert outcome.recorded
    assert seen and all(attempt == failed for attempt in seen)
    [solution] = await solutions(session_factory)
    assert str(solution.incident_id) == incident_id


async def test_planning_proposes_again_for_the_incident_verify_reopened(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await set_mode(session_factory, "LOCAL_STACK", "supervised")
    incident_id, _ = await failed_once(session_factory)
    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.outcome) == ("OPEN", "pending")

    result = await propose(
        session_factory,
        incident_id,
        model(provider(reply(fit_score=0.9, tier="approve"))),
        seq=2,
    )

    # The gate and a person come next, as for any plan.
    assert (result.outcome, result.next_step) == ("NEEDS_APPROVAL", lifecycle.NEXT_REQUEST_APPROVAL)
    assert result.recorded
    reopened = await load_incident(session_factory, incident_id)
    assert reopened.status not in ("RESOLVED", "CLOSED", "VERIFYING")
