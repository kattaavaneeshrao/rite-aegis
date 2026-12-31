"""Ask Aegis (story C-09, plan C9): the Assistant agent looks things up read-only and answers,
streamed as NDJSON; one turn per person at a time; each conversation is its owner's alone."""

import json
from collections.abc import Iterator
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.gateway import LLMGateway
from app.ai.models import no_model, stand_in
from app.ai.providers import StubProvider
from app.api.v1.ask import get_ask_gateway, get_ask_lock, get_ask_sessions, get_ask_tools
from app.ask import tools as ask_tools
from app.ask.tools import AskTools
from app.ask.turn import run_turn
from app.knowledge import KnowledgeService
from app.main import app
from app.models.agent import AgentRun, AgentStep
from app.schemas.audit import AuditActor
from app.services.governance_service import set_agent_paused
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident


def scripted(*steps: dict[str, Any]) -> LLMGateway:
    return LLMGateway(stand_in().config, provider=StubProvider(replies=list(steps)))


def tool(name: str, **arguments: Any) -> dict[str, Any]:
    return {"action": name, "arguments": arguments, "answer": ""}


def answer(text: str) -> dict[str, Any]:
    return {"action": "answer", "arguments": {}, "answer": text}


class FakeTools:
    def __init__(self) -> None:
        self.asked: list[tuple[str, dict[str, Any]]] = []

    async def run(self, name: str, arguments: dict[str, Any], product: str, env: str) -> str:
        self.asked.append((name, arguments))
        return "- INC-1 F01 HIGH OPEN: 502 Bad Gateway on one table\n- INC-2 F20 MEDIUM OPEN: dup"


async def turn(llm: LLMGateway, tools: Any, max_steps: int = 3) -> list[dict[str, Any]]:
    return [
        e
        async for e in run_turn(
            llm,
            tools,
            product="RITESYNC",
            environment="LOCAL_STACK",
            question="What is open?",
            history=[],
            max_steps=max_steps,
            seconds=30,
        )
    ]


async def test_it_looks_things_up_then_answers() -> None:
    tools = FakeTools()
    events = await turn(
        scripted(tool("open_incidents"), answer("Two are open: INC-1 and INC-2.")), tools
    )
    assert [e["type"] for e in events] == [
        "status",
        "tool",
        "result",
        "status",
        "status",
        "answer",
    ]
    assert events[-2] == {"type": "status", "text": "Writing the answer"}
    assert events[2]["summary"] == "- INC-1 F01 HIGH OPEN: 502 Bad Gateway on one table (+1 more)"
    # The stand-in cannot write the answer, so the step's own line leads, then what was found.
    assert events[-1]["type"] == "answer" and events[-1]["tools"] == ["open_incidents"]
    assert events[-1]["text"].startswith("Two are open: INC-1 and INC-2.")
    assert events[-1]["partial"] is True and "INC-1 F01 HIGH OPEN" in events[-1]["text"]
    assert tools.asked == [("open_incidents", {})]


async def test_it_stops_at_the_step_limit_and_when_the_model_is_down() -> None:
    # Out of steps with nothing found, it says so; with lookups made it writes from them.
    events = await turn(scripted(tool("open_incidents")), FakeTools(), max_steps=0)
    assert events[-1] == {"type": "error", "text": "No answer within the steps allowed"}
    looping = scripted(tool("open_incidents"), tool("log_patterns"), answer("INC-1 and INC-2."))
    events = await turn(looping, FakeTools(), max_steps=1)
    assert events[-1]["type"] == "answer" and events[-1]["tools"] == ["open_incidents"]
    down = await turn(LLMGateway(no_model("No AI model is linked")), FakeTools())
    assert down[-1]["type"] == "error"
    assert down[-1]["text"].startswith(
        "The model couldn't answer: No AI model is linked (no_model)"
    )
    assert "ask again" in down[-1]["text"]


# --- The API, against PostgreSQL ---


class MemoryLock:
    def __init__(self) -> None:
        self.held: set[str] = set()

    async def acquire(self, owner: str, seconds: int) -> bool:
        if owner in self.held:
            return False
        self.held.add(owner)
        return True

    async def release(self, owner: str) -> None:
        self.held.discard(owner)


@pytest.fixture
def ask_setup(session_factory: async_sessionmaker[AsyncSession]) -> Iterator[MemoryLock]:
    lock = MemoryLock()
    app.dependency_overrides[get_ask_lock] = lambda: lock
    app.dependency_overrides[get_ask_sessions] = lambda: session_factory
    app.dependency_overrides[get_ask_tools] = lambda: AskTools(
        session_factory, KnowledgeService(session_factory)
    )
    app.dependency_overrides[get_ask_gateway] = lambda: scripted(
        tool("open_incidents"), answer("One is open: the F01 on STG_O2C_ORDERS.")
    )
    try:
        yield lock
    finally:
        for dep in (get_ask_lock, get_ask_sessions, get_ask_tools, get_ask_gateway):
            app.dependency_overrides.pop(dep, None)


def events_of(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


QUESTION = {"question": "What is open?", "product": "RITESYNC", "environment": "LOCAL_STACK"}


async def test_a_question_is_answered_streamed_and_kept_for_its_owner_only(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    ask_setup: MemoryLock,
) -> None:
    await raise_incident(session_factory)
    on_call = await auth_headers(db_client, "OnCall")
    streamed = await db_client.post("/api/v1/ask/stream", json=QUESTION, headers=on_call)
    assert streamed.headers["content-type"].startswith("application/x-ndjson")
    events = events_of(streamed.text)
    assert [e["type"] for e in events] == [
        "conversation",
        "status",
        "tool",
        "result",
        "status",
        "status",
        "answer",
    ]
    assert "F01" in events[3]["summary"]
    conversation_id = events[0]["id"]
    assert ask_setup.held == set()  # the lock is released

    # The turn is a run of the Assistant agent: a step per tool it used, then the answer.
    async with session_factory() as session:
        run = (await session.execute(select(AgentRun))).scalar_one()
        steps = (
            (
                await session.execute(
                    select(AgentStep).where(AgentStep.run_id == run.id).order_by(AgentStep.seq)
                )
            )
            .scalars()
            .all()
        )
    assert (run.capability, run.status, run.outcome, run.trigger) == (
        "ask_turn",
        "completed",
        "answered",
        "ask",
    )
    assert run.workflow_id == f"ask:{conversation_id}"
    assert [s.step_type for s in steps] == ["tool:open_incidents", "write_answer"]

    mine = (await db_client.get(f"/api/v1/ask/{conversation_id}", headers=on_call)).json()
    messages = [(m["role"], m["text"]) for m in mine["data"]["messages"]]
    assert messages[0] == ("person", "What is open?")
    assert messages[1][0] == "agent"
    assert messages[1][1].startswith("One is open: the F01 on STG_O2C_ORDERS.")
    assert mine["data"]["messages"][1]["tools"][0]["tool"] == "open_incidents"

    someone_else = await auth_headers(db_client, "Operator")
    hidden = await db_client.get(f"/api/v1/ask/{conversation_id}", headers=someone_else)
    assert (hidden.status_code, hidden.json()["error"]["code"]) == (404, "CONVERSATION_NOT_FOUND")


async def test_one_turn_at_a_time_and_not_while_the_agent_is_paused(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    ask_setup: MemoryLock,
) -> None:
    on_call = await auth_headers(db_client, "OnCall")
    ask_setup.held.add("oncall@aegis.test")
    busy = await db_client.post("/api/v1/ask/stream", json=QUESTION, headers=on_call)
    assert (busy.status_code, busy.json()["error"]["code"]) == (409, "TURN_IN_PROGRESS")
    ask_setup.held.clear()

    async with session_factory() as session:
        await set_agent_paused(
            session,
            agent_key="assistant",
            product=None,
            environment=None,
            paused=True,
            actor=AuditActor.user("ops@rite.digital"),
            reason="Quiet please",
        )
    paused = await db_client.post("/api/v1/ask/stream", json=QUESTION, headers=on_call)
    assert (paused.status_code, paused.json()["error"]["code"]) == (409, "AGENT_PAUSED")


# --- agents_status and recent_incidents (Aegis v2 refinement) ---


async def test_agents_status_says_which_agents_are_paused_here(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    tools = AskTools(session_factory, KnowledgeService(session_factory))
    before = await tools.run("agents_status", {}, "RITESYNC", "LOCAL_STACK")
    assert before.splitlines()[0] == "No agent is paused in LOCAL_STACK."
    assert "- Assistant agent: running" in before and "PAUSED" not in before
    async with session_factory() as session:
        await set_agent_paused(
            session,
            agent_key="assistant",
            product=None,
            environment=None,
            paused=True,
            actor=AuditActor.user("ops@rite.digital"),
            reason="Quiet please",
        )
    after = await tools.run("agents_status", {}, "RITESYNC", "LOCAL_STACK")
    assert after.splitlines()[0] == "Paused in LOCAL_STACK: Assistant agent."
    assert "- Assistant agent: PAUSED" in after


async def test_recent_incidents_lists_the_latest_in_any_state_newest_first(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    tools = AskTools(session_factory, KnowledgeService(session_factory))
    assert (await tools.run("recent_incidents", {}, "RITESYNC", "LOCAL_STACK")).startswith(
        "No incidents in"
    )
    for entity in ("STG_ONE", "STG_TWO", "STG_THREE", "STG_FOUR"):
        await raise_incident(session_factory, entity=entity)
    listed = await tools.run("recent_incidents", {}, "RITESYNC", "LOCAL_STACK")
    lines = listed.splitlines()
    assert len(lines) == 3  # the default is three
    assert "STG_FOUR" in lines[0] and "STG_ONE" not in listed
    every = await tools.run("recent_incidents", {"limit": 99}, "RITESYNC", "LOCAL_STACK")
    assert len(every.splitlines()) == 4  # a limit above ten is clamped, not refused


async def test_a_lookups_answer_is_cut_at_the_limit_with_a_marker(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for entity in ("STG_ONE", "STG_TWO", "STG_THREE"):
        await raise_incident(session_factory, entity=entity)
    monkeypatch.setattr(ask_tools, "MAX_RESULT_CHARS", 120)
    tools = AskTools(session_factory, KnowledgeService(session_factory))
    text = await tools.run("recent_incidents", {"limit": 10}, "RITESYNC", "LOCAL_STACK")
    assert len(text) == 120 and text.endswith(ask_tools.CUT)
