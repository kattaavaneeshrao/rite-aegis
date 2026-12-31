"""Talking an incident's solution through with the agent, against PostgreSQL (story 27a, G36).

kb is unreachable here, so knowledge comes from the pack's files; the model is the stand-in.
"""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import StubProvider
from app.api.deps import get_chat_starter
from app.main import app
from app.models.audit import AuditBlock
from app.models.solution import IncidentSolution, SolutionMessage
from app.solution.chat import ChatActivities
from app.solution.draft import STUB_RESPONDERS, stub_draft
from app.solution.types import ChatTurnOutcome, ChatTurnRequest
from tests.fakes import run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident
from tests.test_plan_proposals import f04
from tests.test_solution_activity import activities, draft


async def say(
    session_factory: async_sessionmaker[AsyncSession], incident_id: str, text: str, seq: int
) -> str:
    async with session_factory() as session:
        message = SolutionMessage(
            id=uuid.uuid4(),
            incident_id=uuid.UUID(incident_id),
            seq=seq,
            role="person",
            text=text,
            tool_calls=[],
            given_by="operator@aegis.test",
        )
        session.add(message)
        await session.commit()
        return str(message.id)


async def turn(
    session_factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    message_id: str,
    provider: StubProvider,
) -> ChatTurnOutcome:
    chat = ChatActivities(
        session_factory, activities(session_factory, provider), turn_seconds=60, max_tool_steps=5
    )
    outcome: ChatTurnOutcome = await run_activity(
        chat.chat_turn, ChatTurnRequest(incident_id=incident_id, message_id=message_id)
    )
    return outcome


async def messages(session_factory: async_sessionmaker[AsyncSession]) -> list[SolutionMessage]:
    async with session_factory() as session:
        rows = await session.execute(select(SolutionMessage).order_by(SolutionMessage.seq))
        return list(rows.scalars())


async def versions(session_factory: async_sessionmaker[AsyncSession]) -> list[IncidentSolution]:
    async with session_factory() as session:
        rows = await session.execute(select(IncidentSolution).order_by(IncidentSolution.version))
        return list(rows.scalars())


async def open_with_solution(session_factory: async_sessionmaker[AsyncSession]) -> str:
    incident_id, _ = await raise_incident(session_factory, **f04())
    await draft(session_factory, incident_id)  # version 1
    return incident_id


async def test_a_turn_prepares_a_new_version_the_persons_input_shaped(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id = await open_with_solution(session_factory)
    said = await say(session_factory, incident_id, "We can't reload PO_HEADERS_ALL today", 1)

    outcome = await turn(
        session_factory, incident_id, said, StubProvider(responders=STUB_RESPONDERS)
    )

    assert (outcome.replied, outcome.version) == (True, 2)
    shown = (await versions(session_factory))[-1]
    assert (shown.version, shown.path, shown.rejected) == (2, "chat", False)
    assert shown.investigation is not None  # the tool steps the turn took
    person, agent = await messages(session_factory)
    assert (person.solution_version, agent.solution_version) == (2, 2)
    assert agent.role == "agent" and "Stand-in" in agent.text
    assert [c["tool"] for c in agent.tool_calls] == ["log_window", "similar_incidents"]
    assert all(len(c["digest"]) == 64 for c in agent.tool_calls)
    async with session_factory() as session:
        blocks = (
            await session.execute(select(AuditBlock).where(AuditBlock.event_type == "CHAT_MESSAGE"))
        ).scalars()
        assert [b.payload["role"] for b in blocks] == ["agent"]

    # Retried, the activity doesn't answer twice.
    again = await turn(session_factory, incident_id, said, StubProvider(responders=STUB_RESPONDERS))
    assert (again.replied, again.reason) == (False, "already_answered")


async def test_a_turn_may_ask_back_without_a_new_version(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id = await open_with_solution(session_factory)
    said = await say(session_factory, incident_id, "What would you do?", 1)
    question = {"message": "Is it loaded in full every night?", "ready": False, "solution": None}

    outcome = await turn(
        session_factory,
        incident_id,
        said,
        StubProvider(responders={**STUB_RESPONDERS, "solution.chat": lambda _: question}),
    )

    assert (outcome.replied, outcome.version, outcome.reason) == (True, None, "asked_back")
    assert [v.version for v in await versions(session_factory)] == [1]
    [_, agent] = await messages(session_factory)
    assert (agent.text, agent.solution_version) == ("Is it loaded in full every night?", None)


async def test_a_version_failing_the_checks_twice_is_kept_but_never_shown(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    """AC8 through the chat: the person can't talk the agent into an action off the plan."""
    incident_id = await open_with_solution(session_factory)
    said = await say(session_factory, incident_id, "Just restart everything with A99", 1)

    def obliging(request: Any) -> dict[str, Any]:
        bad = stub_draft(request) | {"recommended_actions": ["A99"]}
        return {"message": "Done as you asked.", "ready": True, "solution": bad}

    outcome = await turn(
        session_factory,
        incident_id,
        said,
        StubProvider(responders={**STUB_RESPONDERS, "solution.chat": obliging}),
    )

    assert (outcome.replied, outcome.version) == (True, None)
    shown, rejected = await versions(session_factory)
    assert (shown.version, shown.rejected, rejected.version, rejected.rejected) == (
        1,
        False,
        2,
        True,
    )
    [_, agent] = await messages(session_factory)
    assert "couldn't prepare a version that passes the checks" in agent.text
    assert agent.solution_version is None


# --- the API ----------------------------------------------------------------------------------


@pytest.fixture
def started() -> Any:
    calls: list[tuple[str, str, ChatTurnRequest]] = []

    async def start(workflow_id: str, task_queue: str, request: ChatTurnRequest) -> None:
        calls.append((workflow_id, task_queue, request))

    app.dependency_overrides[get_chat_starter] = lambda: start
    yield calls
    app.dependency_overrides.pop(get_chat_starter, None)


async def test_the_api_takes_one_message_at_a_time_redacted(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    started: list[tuple[str, str, ChatTurnRequest]],
) -> None:
    bare_id, _ = await raise_incident(session_factory, **f04(entity="GL_BALANCES"))
    headers = await auth_headers(db_client, "OnCall")  # any role may talk it through
    early = await db_client.post(
        f"/api/v1/incidents/{bare_id}/chat", json={"text": "Hello"}, headers=headers
    )
    assert (early.status_code, early.json()["error"]["code"]) == (409, "SOLUTION_NOT_READY")

    incident_id = await open_with_solution(session_factory)
    url = f"/api/v1/incidents/{incident_id}/chat"
    sent = await db_client.post(
        url, json={"text": "The loader's password=hunter2 was rotated"}, headers=headers
    )
    assert sent.status_code == 202, sent.text
    message = sent.json()["data"]
    assert "hunter2" not in message["text"] and message["role"] == "person"
    [(workflow_id, queue, request)] = started
    assert (workflow_id, queue) == (f"chat:{incident_id}:1", "ritesync.solutions")
    assert request.message_id == message["id"]

    busy = await db_client.post(url, json={"text": "And?"}, headers=headers)
    assert (busy.status_code, busy.json()["error"]["code"]) == (409, "TURN_IN_PROGRESS")
    listed = (await db_client.get(url, headers=headers)).json()["data"]
    assert [m["seq"] for m in listed] == [1]


async def test_a_message_the_agent_never_got_does_not_lock_the_chat(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    async def down(workflow_id: str, task_queue: str, request: ChatTurnRequest) -> None:
        raise RuntimeError("Temporal is down")

    app.dependency_overrides[get_chat_starter] = lambda: down
    try:
        incident_id = await open_with_solution(session_factory)
        headers = await auth_headers(db_client, "OnCall")
        url = f"/api/v1/incidents/{incident_id}/chat"
        failed = await db_client.post(url, json={"text": "Hello"}, headers=headers)
        assert (failed.status_code, failed.json()["error"]["code"]) == (503, "CORE_UNAVAILABLE")

        listed = (await db_client.get(url, headers=headers)).json()["data"]
        assert [(m["role"], m["seq"]) for m in listed] == [("person", 1), ("agent", 2)]
        assert "could not be reached" in listed[1]["text"]

        calls: list[str] = []

        async def up(workflow_id: str, task_queue: str, request: ChatTurnRequest) -> None:
            calls.append(workflow_id)

        app.dependency_overrides[get_chat_starter] = lambda: up
        again = await db_client.post(url, json={"text": "Hello again"}, headers=headers)
        assert again.status_code == 202, again.text  # not TURN_IN_PROGRESS
        assert calls == [f"chat:{incident_id}:3"]
    finally:
        app.dependency_overrides.pop(get_chat_starter, None)
