"""Incident creation for the agent, the fallback and the API (story 04, detection plan 8).

The first tests need no database; the rest are PostgreSQL tests that run in CI.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from httpx import AsyncClient
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import _detection_data
from app.models.audit import AuditBlock
from app.schemas.incident import MAX_EVIDENCE_LINES, DetectionEventIn
from app.services import incident_service
from app.services.platform_rules import PLATFORM_RULES, STORM, UNCLASSIFIED
from tests.events import generate_f01_event
from tests.fakes import RecordingStarter
from tests.helpers import auth_headers
from tests.incident_helpers import detection, load_incident, raise_incident

LINE = {"time": "2026-10-14T07:39:43.562+00:00", "line": "Fusion returned 502 Bad Gateway"}


def event(**changes: Any) -> DetectionEventIn:
    return DetectionEventIn.model_validate(generate_f01_event().model_dump(mode="json") | changes)


# ---- no database ---------------------------------------------------------------------------


def test_a_plain_api_detection_is_recorded_as_decided_by_the_api() -> None:
    plain = DetectionEventIn(
        event_id="evt-1",
        rule_id="F01",
        product="RITESYNC",
        environment="STALLION_PROD",
        entity="STG_O2C_ORDERS",
        summary="Something broke",
    )
    assert (plain.decided_by, plain.classification, plain.confidence) == ("api", None, None)
    assert plain.evidence == []


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"confidence": 1.5}, "less than or equal to 1"),
        ({"confidence": -0.1}, "greater than or equal to 0"),
        ({"classification": "noise"}, "known_fault"),
        ({"decided_by": "person"}, "agent"),
        ({"priority": "URGENT"}, "CRITICAL"),
        ({"evidence": [LINE] * (MAX_EVIDENCE_LINES + 1)}, "at most 20"),
        ({"evidence": [{"line": "no time"}]}, "time"),
    ],
)
def test_invalid_detection_fields_are_refused(change: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        event(**change)


def test_the_f01_sample_is_a_bip_502_with_evidence() -> None:
    sample = generate_f01_event()
    assert "502 Bad Gateway" in sample.summary
    assert [line.level for line in sample.evidence] == ["info", "error"]
    assert all(line.request_id == "5004" for line in sample.evidence)


def test_the_timeline_entry_says_how_a_detection_was_decided() -> None:
    data = _detection_data(
        detection(
            decided_by="fallback",
            classification="known_fault",
            candidate_ids=["01JA9Z0000000000000000000B"],
            diagnostic_pack={"evidence": [LINE, LINE]},
        )
    )
    assert data["decided_by"] == "fallback"
    assert data["classification"] == "known_fault"
    assert data["candidate_ids"] == ["01JA9Z0000000000000000000B"]
    assert data["evidence_lines"] == 2


def test_the_platform_rules_never_run_an_action() -> None:
    by_code = {rule["code"]: rule for rule in PLATFORM_RULES}
    assert set(by_code) == {UNCLASSIFIED, STORM}
    for rule in PLATFORM_RULES:
        assert rule["default_tier"] == "investigate"
        assert rule["action_code"] is None and rule["enabled"] is True
    assert by_code[UNCLASSIFIED]["grouping_window_seconds"] == 1800  # per component, 30 min
    assert by_code[STORM]["default_priority"] == "HIGH"


# ---- PostgreSQL ----------------------------------------------------------------------------


@pytest.fixture
def starter(monkeypatch: pytest.MonkeyPatch) -> RecordingStarter:
    recording = RecordingStarter()
    monkeypatch.setattr(incident_service, "start_incident_workflow", recording)
    return recording


async def test_evidence_and_how_it_was_decided_reach_the_workflow_redacted(
    db_client: AsyncClient, seeded_catalog: None, starter: RecordingStarter
) -> None:
    payload = event(
        decided_by="fallback",
        classification="known_fault",
        candidate_ids=["01JA9Z0000000000000000000B"],
        evidence=[
            LINE | {"request_id": "5004", "level": "error"},
            {"time": LINE["time"], "line": "retrying with password=hunter2"},
        ],
    ).model_dump(mode="json")
    resp = await db_client.post(
        "/api/v1/incidents/events", json=payload, headers=await auth_headers(db_client)
    )
    assert resp.status_code == 202
    [(_, _, sent)] = starter.calls
    assert (sent.decided_by, sent.classification) == ("fallback", "known_fault")
    assert sent.candidate_ids == ["01JA9Z0000000000000000000B"]
    evidence = sent.diagnostic_pack["evidence"]
    # Times are stored as pydantic writes them (UTC, "Z"); compare the moment, not the text.
    assert datetime.fromisoformat(evidence[0]["time"]) == datetime.fromisoformat(LINE["time"])
    assert {k: v for k, v in evidence[0].items() if k != "time"} == {
        "line": LINE["line"],
        "request_id": "5004",
        "level": "error",
    }
    assert "hunter2" not in evidence[1]["line"]


async def test_the_incident_keeps_how_it_was_decided_and_the_ledger_says_so(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(
        session_factory,
        decided_by="agent",
        classification="known_fault",
        confidence=0.91,
        reasoning="BIP 502 on one table, as F01 describes",
    )
    incident = await load_incident(session_factory, incident_id)
    assert (incident.decided_by, incident.classification, incident.confidence) == (
        "agent",
        "known_fault",
        0.91,
    )
    assert incident.reasoning == "BIP 502 on one table, as F01 describes"
    async with session_factory() as session:
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "INCIDENT_DETECTED")
            )
        ).scalar_one()
    assert block.payload["decided_by"] == "agent"
    assert block.payload["confidence"] == 0.91


async def test_an_api_incident_reads_as_before(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    incident = await load_incident(session_factory, incident_id)
    assert (incident.decided_by, incident.classification, incident.priority) == (
        "api",
        None,
        "MEDIUM",
    )


async def test_an_unknown_fault_takes_its_priority_from_impact(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(
        session_factory,
        rule=UNCLASSIFIED,
        entity="ritesync-loader",
        summary="Error rate  12/min on ritesync-loader,\nusually 2/min",
        decided_by="fallback",
        classification="new_anomaly",
        priority="LOW",
        occurred_at=datetime.now(UTC).isoformat(),
        event_id=f"evt-{uuid.uuid4().hex[:8]}",
    )
    incident = await load_incident(session_factory, incident_id)
    assert (incident.rule_id, incident.tier, incident.priority) == (
        UNCLASSIFIED,
        "investigate",
        "LOW",
    )
    # No "Unclassified anomaly on ...": an unknown fault is titled by what was seen.
    assert incident.title == "Error rate 12/min on ritesync-loader, usually 2/min"


async def test_the_api_returns_the_detection_fields(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
) -> None:
    incident_id, _ = await raise_incident(
        session_factory, decided_by="fallback", classification="known_fault"
    )
    resp = await db_client.get(
        f"/api/v1/incidents/{incident_id}", headers=await auth_headers(db_client)
    )
    data = resp.json()["data"]
    assert (data["decided_by"], data["classification"], data["confidence"]) == (
        "fallback",
        "known_fault",
        None,
    )
