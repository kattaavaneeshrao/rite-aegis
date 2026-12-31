"""The incident, resolution, agent and kill-switch APIs against PostgreSQL."""

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import IncidentActivities
from app.services import incident_control
from app.workflows.types import CloseIncidentRequest
from tests.fakes import OracleGate, run_activity
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident
from tests.test_remediation_agent import propose


async def closed_incident(session_factory: async_sessionmaker[AsyncSession], **changes: Any) -> str:
    incident_id, _ = await raise_incident(session_factory, **changes)
    await propose(session_factory, OracleGate(), incident_id, 1)
    await run_activity(
        IncidentActivities(session_factory).close_incident,
        CloseIncidentRequest(
            incident_id=incident_id,
            close_reason="fault_cleared",
            actor="system:incident-workflow",
            actor_type="system",
            reason="The rule was quiet for its grouping window",
        ),
    )
    return incident_id


async def test_list_shows_the_new_columns_and_filters(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    open_id, _ = await raise_incident(session_factory, entity="STG_AR_INVOICES")
    closed_id = await closed_incident(session_factory)
    headers = await auth_headers(db_client, "CodeOwner")

    everything = (await db_client.get("/api/v1/incidents", headers=headers)).json()["data"]
    assert {row["id"] for row in everything} == {open_id, closed_id}
    row = next(r for r in everything if r["id"] == closed_id)
    for column in ("entity", "tier", "priority", "status", "outcome", "duration_seconds"):
        assert column in row
    assert (row["outcome"], row["needs_review"]) == ("would_run", True)

    async def ids(query: str) -> set[str]:
        resp = await db_client.get(f"/api/v1/incidents?{query}", headers=headers)
        return {r["id"] for r in resp.json()["data"]}

    assert await ids("state=open") == {open_id}
    assert await ids("state=closed") == {closed_id}
    assert await ids("review=needs_review") == {closed_id}
    # F01's priority is its catalog severity, medium (decision G5).
    assert await ids("tier=auto&priority=MEDIUM") == {open_id, closed_id}
    assert await ids("scope=environment&environment=STALLION_PROD") == set()
    assert await ids("scope=environment&environment=LOCAL_STACK") == {open_id, closed_id}


async def test_incident_story_endpoints(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id = await closed_incident(session_factory)
    headers = await auth_headers(db_client, "CodeOwner")
    base = f"/api/v1/incidents/{incident_id}"

    timeline = (await db_client.get(f"{base}/timeline", headers=headers)).json()["data"]
    assert [e["type"] for e in timeline] == [
        "DETECTED",
        "DECISION_RECORDED",
        "CLOSED",
        "RESOLUTION_RECORDED",
    ]
    [decision] = (await db_client.get(f"{base}/decisions", headers=headers)).json()["data"]
    assert decision["outcome"] == "SHADOW"
    assert decision["would_be"] == {"outcome": "RUN", "check": 10, "reason": "all_checks_passed"}
    audit = (await db_client.get(f"{base}/audit", headers=headers)).json()["data"]
    assert [b["event_type"] for b in audit] == [
        "INCIDENT_DETECTED",
        "ACTION_DECIDED",
        "INCIDENT_CLOSED",
        "RESOLUTION_RECORDED",
    ]
    resolution = (await db_client.get(f"{base}/resolution", headers=headers)).json()["data"]
    assert (resolution["review_status"], resolution["shadow"]) == ("needs_review", True)


async def test_open_incident_has_no_resolution_yet(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    headers = await auth_headers(db_client)

    resp = await db_client.get(f"/api/v1/incidents/{incident_id}/resolution", headers=headers)

    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "RESOLUTION_NOT_FOUND"


async def test_categorising_clears_the_flag_and_is_audited(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id = await closed_incident(session_factory)
    headers = await auth_headers(db_client)
    url = f"/api/v1/incidents/{incident_id}/resolution:categorise"

    first = await db_client.post(url, json={"category": "self_cleared"}, headers=headers)
    assert first.status_code == 200
    data = first.json()["data"]
    assert (data["category"], data["review_status"]) == ("self_cleared", "categorised")
    assert data["categorised_by"] == "operator@aegis.test"
    assert data["knowledge_eligible"] is False

    no_reason = await db_client.post(url, json={"category": "false_positive"}, headers=headers)
    assert no_reason.json()["error"]["code"] == "REASON_REQUIRED"

    no_note = await db_client.post(
        url, json={"category": "fixed_manually", "reason": "DBA confirmed"}, headers=headers
    )
    assert no_note.json()["error"]["code"] == "NOTE_REQUIRED"

    manual = await db_client.post(
        url,
        json={
            "category": "fixed_manually",
            "note": "Killed the blocking session",
            "reason": "DBA confirmed they fixed it",
        },
        headers=headers,
    )
    data = manual.json()["data"]
    assert (data["resolution_type"], data["knowledge_eligible"]) == ("manual", True)

    timeline = (
        await db_client.get(f"/api/v1/incidents/{incident_id}/timeline", headers=headers)
    ).json()["data"]
    assert [e["type"] for e in timeline].count("RESOLUTION_CATEGORISED") == 2
    listed = (await db_client.get("/api/v1/incidents?review=needs_review", headers=headers)).json()
    assert listed["data"] == []


async def test_code_owners_cannot_close_or_categorise(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id = await closed_incident(session_factory)
    headers = await auth_headers(db_client, "CodeOwner")
    base = f"/api/v1/incidents/{incident_id}"

    close = await db_client.post(f"{base}:close", json={"reason": "done"}, headers=headers)
    categorise = await db_client.post(
        f"{base}/resolution:categorise", json={"category": "duplicate"}, headers=headers
    )

    assert close.status_code == categorise.status_code == 403


async def test_close_signals_the_incident_workflow(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    signals: list[tuple[str, str, Any]] = []

    class Handle:
        def __init__(self, workflow_id: str) -> None:
            self.workflow_id = workflow_id

        async def signal(self, name: str, arg: Any = None) -> None:
            signals.append((self.workflow_id, name, arg))

    class Client:
        def get_workflow_handle(self, workflow_id: str) -> Handle:
            return Handle(workflow_id)

    async def fake_client() -> Client:
        return Client()

    monkeypatch.setattr(incident_control, "get_core_client", fake_client)
    headers = await auth_headers(db_client)

    resp = await db_client.post(
        f"/api/v1/incidents/{incident_id}:close", json={"reason": "Lock released"}, headers=headers
    )

    assert resp.status_code == 202
    [(workflow_id, name, request)] = signals
    assert (workflow_id, name) == ("incident:test", "close_requested")
    assert (request.actor, request.reason) == ("operator@aegis.test", "Lock released")

    # A different table: the first incident is still open, and a grouping key has one at most.
    closed_id = await closed_incident(session_factory, entity="STG_AR_INVOICES")
    again = await db_client.post(
        f"/api/v1/incidents/{closed_id}:close", json={"reason": "again"}, headers=headers
    )
    assert again.json()["error"]["code"] == "ALREADY_CLOSED"


async def test_agents_registry_and_run_history(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    await propose(session_factory, OracleGate(), incident_id, 1)
    headers = await auth_headers(db_client)

    agents = (await db_client.get("/api/v1/agents", headers=headers)).json()["data"]
    by_key = {agent["key"]: agent for agent in agents}
    assert set(by_key) == {
        "planning",
        "detect",
        "diagnose",
        "assistant",
        "verify",
        "oversight",
        "audit",
        "coding",
        # The SDLC Service's stage agents (0058): they run in that service, not here.
        "sdlc_planner",
        "sdlc_pre_qa",
        "sdlc_coder",
        "sdlc_reviewer",
        "sdlc_post_qa",
    }
    assert by_key["planning"]["identity"] == "aegis-planning"
    assert by_key["planning"]["decisions_24h"] == 1
    # No heartbeat yet in a test: deployed but not reporting.
    assert by_key["planning"]["status"] == "degraded"
    # The Assistant agent (Ask Aegis, commentary, shift reports) and the Audit agent (the hourly
    # chain check), Verify (B6) and Oversight (every decision, from B7) run; only the Coding agent
    # is planned.
    assert by_key["assistant"]["status"] == by_key["audit"]["status"] == "degraded"
    assert by_key["oversight"]["status"] == "degraded"
    assert by_key["audit"]["name"] == "Audit agent" and by_key["audit"]["identity"] == "aegis-audit"
    assert by_key["coding"]["status"] == "planned"
    # No Aegis worker beats for the SDLC agents, so none is ever "degraded": Planned until the
    # service is wired in (S10).
    assert {by_key[k]["status"] for k in by_key if k.startswith("sdlc_")} == {"planned"}
    assert by_key["verify"]["status"] == "degraded"
    # The Detect agent runs (story 12) in each environment's mode, shadow at first (0047).
    assert by_key["detect"]["status"] == "degraded"
    assert {m["mode"] for m in by_key["detect"]["modes"]} == {"shadow"}
    assert by_key["planning"]["modes"] is None
    # The Diagnose agent (story 22) runs in the planning agent's worker.
    assert by_key["diagnose"]["status"] == "degraded"

    runs = (await db_client.get("/api/v1/agents/planning/runs", headers=headers)).json()
    assert [run["outcome"] for run in runs["data"]] == ["SHADOW"]

    code_owner = await auth_headers(db_client, "CodeOwner")
    denied = await db_client.get("/api/v1/agents", headers=code_owner)
    assert denied.status_code == 403


async def test_kill_switch_state_is_readable_by_everyone(db_client: AsyncClient) -> None:
    headers = await auth_headers(db_client, "CodeOwner")

    resp = await db_client.get("/api/v1/killswitch", headers=headers)

    assert resp.status_code == 200
    assert resp.json()["data"]["on"] is False
