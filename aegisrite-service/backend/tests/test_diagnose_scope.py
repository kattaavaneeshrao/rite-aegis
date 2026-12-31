"""Diagnose's scope (Aegis v2 B3): the boxes an incident touches, related open incidents and a
suggested merge, worked out by code from the saved System Map; and what the Diagnose activity
writes with it (the scope, the timeline events, the timed-out flag)."""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import IncidentActivities
from app.ai.providers import StubProvider
from app.integrations.boxes import scope_boxes
from app.models.product import Environment, Product
from app.models.system_map import MapVersion
from app.solution.draft import STUB_RESPONDERS
from app.solution.scope import IncidentView, build_scope
from app.workflows.types import DiagnoseTimeoutRequest
from tests.fakes import run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident, timeline_types
from tests.test_solution_activity import activities, draft, solutions

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=UTC)


def box(cid: str, type_: str, **values: Any) -> dict[str, Any]:
    return {"id": cid, "type": type_, "name": cid.upper(), "x": 1, "y": 1, "values": values}


API = box("api", "backend", components=["ritesync-api"], rules=["F01"])
DB = box("db", "database", engine="PostgreSQL", host="db.example.com")
UI = box("ui", "frontend", url="https://app.example.com")
QUEUE = box("queue", "bus", brokers=["k:9092"])
LINKS = [
    {"id": "l1", "a": "api", "b": "db", "label": "Reads from"},
    {"id": "l2", "a": "ui", "b": "api", "label": ""},
    {"id": "l3", "a": "db", "b": "aegis"},  # an end that is not a monitored box
]
BODY = {"components": [box("aegis", "aegis"), API, DB, UI, QUEUE], "links": LINKS}


def view(name: str, **changes: Any) -> IncidentView:
    fields: dict[str, Any] = {
        "id": uuid.uuid5(uuid.NAMESPACE_DNS, name),
        "title": f"Incident {name}",
        "status": "OPEN",
        "rule": "F01",
        "entity": "STG_ORDERS",
        "component": "ritesync-api",
        "first_seen": NOW,
        "last_seen": NOW,
    }
    return IncidentView(**(fields | changes))


# --- the boxes ---


def test_the_scope_is_the_incidents_box_and_the_boxes_linked_to_it() -> None:
    boxes = scope_boxes(BODY, component="ritesync-api", rule=None)
    assert [(b["box_id"], b["kind"], b["relation"]) for b in boxes] == [
        ("api", "backend", "origin"),
        ("db", "database", "linked (Reads from)"),
        ("ui", "frontend", "linked"),
    ]
    assert boxes[0]["name"] == "API"


def test_an_incident_on_no_box_touches_no_box() -> None:
    assert scope_boxes(BODY, component="something-else", rule="U01") == []
    assert scope_boxes({}, component="ritesync-api", rule=None) == []


def test_a_probe_incident_is_found_through_its_probe_component() -> None:
    boxes = scope_boxes(BODY, component="map/db", rule=None)
    assert [b["box_id"] for b in boxes] == ["db", "api"]


# --- related incidents and the suggested merge ---


def test_incidents_on_the_same_component_are_related_and_the_oldest_is_the_merge_target() -> None:
    mine = view("mine")
    older = view("older", first_seen=NOW - timedelta(minutes=5), entity="OTHER")
    scope = build_scope(BODY, mine, [older, view("newer", entity="OTHER")])
    assert [r["incident_id"] for r in scope["related_incidents"]] == [
        str(older.id),
        str(uuid.uuid5(uuid.NAMESPACE_DNS, "newer")),
    ]
    assert scope["related_incidents"][0]["reason"] == "same component (ritesync-api)"
    assert scope["suggested_merge"]["incident_id"] == str(older.id)
    assert "may be one problem" in scope["suggested_merge"]["reason"]
    assert scope["suggested_merge"]["reason"].startswith("Same component (ritesync-api)")


def test_the_same_entity_relates_incidents_of_other_components() -> None:
    scope = build_scope(BODY, view("mine"), [view("other", component="ritesync-loader")])
    [related] = scope["related_incidents"]
    assert related["reason"] == "same entity (STG_ORDERS)"
    assert related["component"] == "ritesync-loader"
    assert scope["suggested_merge"] is not None


def test_an_incident_on_a_linked_box_is_related_but_not_suggested_for_merging() -> None:
    probe = view("probe", component="map/db", entity="map-db", rule="U01")
    scope = build_scope(BODY, view("mine"), [probe])
    [related] = scope["related_incidents"]
    assert related["reason"] == "on the linked box DB (linked (Reads from))"
    assert scope["suggested_merge"] is None


def test_unrelated_and_out_of_window_incidents_are_left_out() -> None:
    unrelated = view("unrelated", component="ritesync-loader", entity="OTHER", rule="F19")
    stale = view("stale", last_seen=NOW - timedelta(hours=3), first_seen=NOW - timedelta(hours=4))
    future = view("future", first_seen=NOW + timedelta(hours=3), last_seen=NOW + timedelta(hours=3))
    scope = build_scope(BODY, view("mine"), [unrelated, stale, future], window_seconds=900)
    assert scope["related_incidents"] == []
    assert scope["suggested_merge"] is None
    # An incident is never related to itself.
    assert build_scope(BODY, view("mine"), [view("mine")])["related_incidents"] == []


def test_with_no_map_the_scope_still_finds_related_incidents() -> None:
    scope = build_scope(None, view("mine"), [view("twin")])
    assert scope["affected_boxes"] == []
    assert len(scope["related_incidents"]) == 1


# --- what the activity writes ---


async def save_linked_map(session_factory: async_sessionmaker[AsyncSession]) -> None:
    async with session_factory() as session:
        env = (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == "LOCAL_STACK")
            )
        ).scalar_one()
        session.add(
            MapVersion(
                environment_id=env.id,
                number=1,
                body=BODY,
                tests={},
                saved_by="admin@rite.digital",
                saved_at=datetime.now(UTC),
                reason="Linked boxes",
            )
        )
        await session.commit()


def pack(component: str) -> dict[str, Any]:
    return {
        "evidence": [
            {
                "time": NOW.isoformat(),
                "line": f"Something failed in {component}",
                "level": "error",
                "component": component,
            }
        ]
    }


async def test_the_draft_carries_its_scope_and_the_timeline_says_diagnose_ran(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await save_linked_map(session_factory)
    other_id, _ = await raise_incident(
        session_factory, rule="U01", entity="map-db", diagnostic_pack=pack("map/db")
    )
    incident_id, _ = await raise_incident(
        session_factory, rule="F01", entity="STG_O2C_ORDERS", diagnostic_pack=pack("ritesync-api")
    )

    outcome = await draft(session_factory, incident_id, StubProvider(responders=STUB_RESPONDERS))

    assert outcome.recorded
    [solution] = [s for s in await solutions(session_factory) if str(s.incident_id) == incident_id]
    scope = solution.scope
    assert scope is not None
    assert [(b["box_id"], b["relation"]) for b in scope["affected_boxes"]] == [
        ("api", "origin"),
        ("db", "linked (Reads from)"),
        ("ui", "linked"),
    ]
    [related] = scope["related_incidents"]
    assert related["incident_id"] == other_id
    assert related["status"] in ("OPEN", "LOGGED_ONLY", "HELD")
    assert scope["suggested_merge"] is None  # a linked box alone is not a reason to merge
    assert solution.diagnose_timed_out is False
    types = await timeline_types(session_factory, incident_id)
    assert types.index("DIAGNOSE_STARTED") < types.index("SOLUTION_PROPOSED")
    assert types.index("SOLUTION_PROPOSED") < types.index("DIAGNOSE_COMPLETED")
    assert types.count("DIAGNOSE_STARTED") == 1


async def test_a_second_run_of_the_activity_does_not_repeat_diagnose_started(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    solver = activities(session_factory)
    await solver._note_started(uuid.UUID(incident_id), "opened")
    await solver._note_started(uuid.UUID(incident_id), "opened")  # a retry
    assert (await timeline_types(session_factory, incident_id)).count("DIAGNOSE_STARTED") == 1


async def test_a_diagnosis_that_lands_after_planning_went_ahead_says_so(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    request = DiagnoseTimeoutRequest(incident_id=incident_id, trigger="opened", waited_seconds=90)
    activities_ = IncidentActivities(session_factory)
    assert await run_activity(activities_.record_diagnose_timeout, request) is True
    assert await run_activity(activities_.record_diagnose_timeout, request) is False  # once
    assert (await timeline_types(session_factory, incident_id)).count("DIAGNOSE_TIMED_OUT") == 1

    await draft(session_factory, incident_id)

    [solution] = await solutions(session_factory)
    assert solution.diagnose_timed_out is True
    types = await timeline_types(session_factory, incident_id)
    assert types.index("DIAGNOSE_TIMED_OUT") < types.index("DIAGNOSE_COMPLETED")


async def test_a_closed_incident_gets_no_timeout_note(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    request = DiagnoseTimeoutRequest(
        incident_id=str(uuid.uuid4()), trigger="opened", waited_seconds=90
    )
    assert (
        await run_activity(IncidentActivities(session_factory).record_diagnose_timeout, request)
        is False
    )


async def test_the_solution_api_returns_scope_and_the_timed_out_flag(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    await save_linked_map(session_factory)
    incident_id, _ = await raise_incident(
        session_factory, rule="F01", entity="STG_O2C_ORDERS", diagnostic_pack=pack("ritesync-api")
    )
    await draft(session_factory, incident_id)

    headers = await auth_headers(db_client, "Operator")
    got = await db_client.get(f"/api/v1/incidents/{incident_id}/solution", headers=headers)

    data = got.json()["data"]
    assert data["diagnose_timed_out"] is False
    assert data["scope"]["affected_boxes"][0] == {
        "box_id": "api",
        "name": "API",
        "kind": "backend",
        "relation": "origin",
    }
    assert data["scope"]["related_incidents"] == []
    assert data["scope"]["suggested_merge"] is None
