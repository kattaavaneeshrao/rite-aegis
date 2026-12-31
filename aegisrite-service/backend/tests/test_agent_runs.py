"""The agents' run history (Aegis v2 B2): the model's reasoning kept beside each step, redacted
and cut to 2,000 characters; and GET /agents/{key}/runs/{run_id}, which returns a run with its
steps.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.agent import AgentRun, AgentStep
from app.services.agent_runs import (
    RATIONALE_MAX,
    RunStep,
    activity_workflow_id,
    clean_rationale,
    digest,
    record_agent_run,
)
from tests.fakes import run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident
from tests.test_plan_fit import DOUBT, model, propose

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=UTC)
SECRET = "password=hunter2-correct-horse"


# --- No database ---


def test_a_rationale_is_redacted_before_it_is_kept() -> None:
    kept = clean_rationale(f"Mail bob@example.com, who set {SECRET}, about the 502.")
    assert kept is not None
    assert "bob@example.com" not in kept and "hunter2" not in kept
    assert "[REDACTED:EMAIL]" in kept and "about the 502." in kept


def test_a_long_rationale_is_cut_to_the_limit_with_a_mark() -> None:
    kept = clean_rationale("The lock timed out. " * 400)
    assert kept is not None and len(kept) == RATIONALE_MAX == 2000
    assert kept.endswith("…")
    assert clean_rationale("x" * RATIONALE_MAX) == "x" * RATIONALE_MAX


def test_a_secret_across_the_cut_is_redacted_whole_not_left_half_in() -> None:
    # Redacting comes first, so a secret that straddles character 2,000 never leaves a part.
    text = "a" * (RATIONALE_MAX - 12) + " " + SECRET + " and more text after it"
    kept = clean_rationale(text)
    assert kept is not None and len(kept) <= RATIONALE_MAX
    assert "hunter2" not in kept and "correct-horse" not in kept


def test_nothing_or_blank_is_no_rationale() -> None:
    assert clean_rationale(None) is None
    assert clean_rationale("  \n ") is None


async def test_the_activity_helper_names_no_workflow_outside_one() -> None:
    assert activity_workflow_id("fallback") == "fallback"

    async def inside() -> str:
        return activity_workflow_id("fallback")

    assert await run_activity(inside, workflow_id="wf-1") == "wf-1"


# --- Against PostgreSQL ---


async def _run(
    session_factory: async_sessionmaker[AsyncSession],
    agent: str = "assistant",
    *,
    completed: bool = True,
    steps: list[RunStep] | None = None,
) -> uuid.UUID:
    async with session_factory() as session:
        run_id = await record_agent_run(
            session,
            agent,
            capability="ask_turn",
            product="RITESYNC",
            environment="LOCAL_STACK",
            workflow_id="ask:test",
            trigger="ask",
            completed=completed,
            outcome="answered" if completed else "error",
            started_at=NOW,
            steps=steps or [],
        )
        await session.commit()
    assert run_id is not None
    return run_id


async def test_a_step_keeps_its_rationale_redacted_and_cut(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    long = f"{SECRET} " + "Because the loader retried. " * 200
    run_id = await _run(
        session_factory,
        steps=[
            RunStep("look", 5, input={"q": 1}, output={"a": 2}, rationale=long),
            RunStep("write", 7),
        ],
    )
    async with session_factory() as session:
        steps = (
            (await session.execute(select(AgentStep).where(AgentStep.run_id == run_id)))
            .scalars()
            .all()
        )
    by_type = {s.step_type: s for s in steps}
    kept = by_type["look"].rationale
    assert kept is not None and len(kept) == RATIONALE_MAX and "hunter2" not in kept
    assert kept.startswith("password=[REDACTED:SECRET]")
    assert by_type["look"].input_digest == digest({"q": 1})
    assert by_type["write"].rationale is None


async def test_a_run_for_an_unknown_agent_is_not_written(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    async with session_factory() as session:
        written = await record_agent_run(
            session,
            "nobody",
            capability="x",
            product="P",
            environment="E",
            workflow_id="w",
            trigger="t",
            completed=True,
            outcome=None,
            started_at=NOW,
        )
    assert written is None


async def test_a_failed_run_is_kept_and_the_status_column_takes_nothing_else(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    run_id = await _run(session_factory, completed=False)
    async with session_factory() as session:
        run = await session.get(AgentRun, run_id)
    assert run is not None and (run.status, run.outcome) == ("failed", "error")
    with pytest.raises(IntegrityError):
        async with session_factory() as session:
            await session.execute(update(AgentRun).values(status="running"))
            await session.commit()


async def test_the_planning_agent_keeps_the_fits_reasoning_redacted(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    leaky = {**DOUBT, "reasoning": f"The log shows {SECRET} and bob@example.com for a lock."}

    await propose(session_factory, model(leaky), incident_id)

    async with session_factory() as session:
        steps = (await session.execute(select(AgentStep).order_by(AgentStep.seq))).scalars().all()
    assert [(s.step_type, s.rationale is not None) for s in steps] == [
        ("build_input", False),
        ("plan_fit", True),
        ("policy_decision", False),
        ("record", False),
    ]
    assert steps[1].rationale == (
        "The log shows password=[REDACTED:SECRET] and [REDACTED:EMAIL] for a lock."
    )


# --- GET /agents/{key}/runs/{run_id} ---


async def test_a_run_comes_with_its_steps_in_order(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    run_id = await _run(
        session_factory,
        steps=[
            RunStep("tool:open_incidents", 12, input={"a": 1}, output="two", rationale="Why: x"),
            RunStep("write_answer", 30, output="answer"),
        ],
    )
    headers = await auth_headers(db_client, "Operator")

    resp = await db_client.get(f"/api/v1/agents/assistant/runs/{run_id}", headers=headers)

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert (data["id"], data["capability"], data["status"], data["outcome"]) == (
        str(run_id),
        "ask_turn",
        "completed",
        "answered",
    )
    assert (data["product"], data["environment"], data["trigger"]) == (
        "RITESYNC",
        "LOCAL_STACK",
        "ask",
    )
    assert [(s["seq"], s["step_type"], s["rationale"]) for s in data["steps"]] == [
        (1, "tool:open_incidents", "Why: x"),
        (2, "write_answer", None),
    ]
    assert data["steps"][0]["input_digest"] == digest({"a": 1})
    assert set(data["steps"][0]) == {
        "seq",
        "step_type",
        "input_digest",
        "output_digest",
        "latency_ms",
        "policy_outcome",
        "rationale",
    }
    # The list shows the same run, without its steps.
    listed = (await db_client.get("/api/v1/agents/assistant/runs", headers=headers)).json()
    assert [r["id"] for r in listed["data"]] == [str(run_id)]
    assert "steps" not in listed["data"][0]


async def test_a_run_that_is_not_there_or_is_another_agents_is_a_404(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    run_id = await _run(session_factory)
    headers = await auth_headers(db_client, "Admin")

    missing = await db_client.get(f"/api/v1/agents/assistant/runs/{uuid.uuid4()}", headers=headers)
    elsewhere = await db_client.get(f"/api/v1/agents/detect/runs/{run_id}", headers=headers)
    no_agent = await db_client.get(f"/api/v1/agents/nobody/runs/{run_id}", headers=headers)
    malformed = await db_client.get("/api/v1/agents/assistant/runs/not-an-id", headers=headers)

    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "AGENT_RUN_NOT_FOUND")
    assert (elsewhere.status_code, elsewhere.json()["error"]["code"]) == (
        404,
        "AGENT_RUN_NOT_FOUND",
    )
    assert (no_agent.status_code, no_agent.json()["error"]["code"]) == (404, "AGENT_NOT_FOUND")
    assert malformed.status_code == 422


async def test_runs_are_for_the_roles_that_read_the_agents(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    run_id = await _run(session_factory)
    url = f"/api/v1/agents/assistant/runs/{run_id}"

    for role in ("Admin", "Operator", "OnCall", "SecOps"):
        headers = await auth_headers(db_client, role)
        assert (await db_client.get(url, headers=headers)).status_code == 200
    denied = await db_client.get(url, headers=await auth_headers(db_client, "CodeOwner"))
    assert denied.status_code == 403
    assert (await db_client.get(url)).status_code == 401
