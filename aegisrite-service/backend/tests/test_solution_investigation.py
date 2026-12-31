"""An unknown anomaly investigated before it is explained, against PostgreSQL (story 23).

The tools read Aegis's own records: the candidates around the incident (the log window), and
the other incidents on its table. kb is unreachable, so knowledge comes from the pack's files.
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.ai.providers import StubProvider
from app.models.solution import IncidentSolution
from app.solution.context import gather_context
from app.solution.draft import STUB_RESPONDERS
from app.solution.tools import InvestigationTools
from tests.incident_helpers import raise_incident
from tests.test_detection_activities import T0, candidate_json, receive
from tests.test_solution_activity import activities, draft

STALLED = "Loader thread pool exhausted while loading GL_JE_LINES"


def anomaly(**changes: Any) -> dict[str, Any]:
    return {
        "rule": "U01",
        "entity": "GL_JE_LINES",
        "summary": "An error no known fault describes on GL_JE_LINES",
        "occurred_at": T0.isoformat(),
        "diagnostic_pack": {
            "evidence": [
                {
                    "time": T0.isoformat(),
                    "line": STALLED,
                    "level": "error",
                    "component": "ritesync-loader",
                }
            ]
        },
    } | changes


async def test_an_unknown_anomaly_is_investigated_and_explained_without_an_action(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await receive(
        session_factory,
        candidate_json(
            7,
            kind="new_error_type",
            rule_code=None,
            match=None,
            entity="GL_JE_LINES",
            group_key="anomaly:ritesync-loader:7",
            evidence=[
                {
                    "signal_id": "01JA9Z00000000000000001007",
                    "time": T0.isoformat(),
                    "level": "error",
                    "component": "ritesync-loader",
                    "line": "Loader heartbeat missed for 120 s",
                }
            ],
        ),
    )
    incident_id, _ = await raise_incident(session_factory, **anomaly())

    outcome = await draft(session_factory, incident_id, StubProvider(responders=STUB_RESPONDERS))

    assert (outcome.recorded, outcome.source) == (True, "agent")
    async with session_factory() as session:
        solution = (await session.execute(select(IncidentSolution))).scalar_one()
    assert solution.path == "investigate"
    assert solution.recommended_plan == []
    # LOCAL_STACK has no saved map, so nobody is routed to, and it says where to set one.
    assert solution.note == (
        "No known fix was found, so a person has to decide what to do. "
        "No owner is set for ritesync-loader: add one as the default owner, on the Aegis box "
        "of the LOCAL_STACK System Map, so incidents like this reach them."
    )
    assert solution.investigation is not None
    calls = solution.investigation["tool_calls"]
    assert [c["tool"] for c in calls] == ["log_window", "similar_incidents"]
    assert "Loader heartbeat missed" in calls[0]["found"]  # the candidate around it
    assert solution.investigation["likely_causes"][0]["evidence"] == ["e1"]


async def test_the_tools_read_the_window_and_the_tables_other_incidents(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await raise_incident(session_factory, rule="F01", entity="GL_JE_LINES")
    incident_id, _ = await raise_incident(session_factory, **anomaly())
    solver = activities(session_factory)
    context = await gather_context(session_factory, solver.knowledge, uuid_of(incident_id))
    assert context is not None
    # The catalog options an unknown anomaly may suggest, each for a person to approve.
    assert context.allowed and "A02" not in context.allowed  # A02 needs an object
    assert all(option["needs_approval"] for option in context.options)

    tools = InvestigationTools(session_factory, solver.knowledge)
    recent = await tools.run("recent_incidents", {"hours": 99}, context)  # clamped to 48
    assert "F01" in recent and incident_id not in recent
    nothing = await tools.run("log_window", {"minutes": 5}, context)
    assert "No other lines" in nothing
    unknown = await tools.run("delete_everything", {}, context)
    assert "no tool" in unknown


def uuid_of(text: str) -> Any:
    import uuid

    return uuid.UUID(text)
