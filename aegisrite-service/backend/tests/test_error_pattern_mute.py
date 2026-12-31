"""Muting an error pattern a person decided is noise: still counted in Log Patterns, never an
incident again until unmuted; from its incident (a Suspected one is also dismissed) or from Log
Patterns. Audited.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.detection import DetectionCandidate
from app.models.signal_state import LogTemplate
from app.services import incident_control
from app.services.error_patterns import muted_patterns
from app.services.system_health import HourRow, patterns
from app.signals.anomaly import AnomalyChecks
from app.signals.anomaly.store import save_templates
from app.signals.anomaly.templates import TemplateRecord, hour_of, template_id
from tests.helpers import auth_headers
from tests.incident_helpers import audit_count, raise_incident
from tests.test_anomaly_checks import CONFIG, LOADER, ORA, T0, line

TEMPLATE = "ORA-04031: unable to allocate <NUM> bytes of shared memory"
TID = template_id(TEMPLATE)
ENV = "LOCAL_STACK"


# --- No database ---


def test_a_muted_pattern_is_recorded_but_never_raised() -> None:
    c = AnomalyChecks.create(CONFIG, {})
    raised = [x for n in range(3) for x in c.observe(line(ORA.format(n), at=T0))]
    [candidate] = raised
    tid = str(candidate.details["template_id"])

    muted = AnomalyChecks.create(CONFIG, {})
    muted.templates.set_muted({(*LOADER, tid)})
    again = [
        x
        for n in range(5)
        for x in muted.observe(line(ORA.format(n), at=T0 + timedelta(seconds=n)))
    ]
    assert again == []
    assert len(muted.templates.dirty()) == 1  # still counted
    # Unmuted, it is raised once more (it is still new).
    muted.templates.set_muted(set())
    assert muted.observe(line(ORA.format(9), at=T0 + timedelta(seconds=9)))


def test_log_patterns_say_which_are_muted() -> None:
    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    rows = [
        HourRow("loader", "a" * 16, hour_of(now), "T a", 5),
        HourRow("loader", "b" * 16, hour_of(now), "T b", 3),
    ]
    found = patterns(
        rows,
        now=now,
        first_seen={},
        new_within=timedelta(hours=24),
        rise_factor=3.0,
        muted=frozenset({("loader", "a" * 16)}),
    )
    assert {p.template_id: p.muted for p in found} == {"a" * 16: True, "b" * 16: False}


# --- against PostgreSQL ------------------------------------------------------------------------


class _Core:
    """Stands in for Core: records the signals sent to incident workflows."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, Any]] = []

    def get_workflow_handle(self, workflow_id: str) -> "_Core":
        return self

    async def signal(self, name: str, arg: Any = None) -> None:
        self.sent.append((name, arg))


@pytest.fixture
def core(monkeypatch: pytest.MonkeyPatch) -> _Core:
    signals = _Core()

    async def client() -> _Core:
        return signals

    monkeypatch.setattr(incident_control, "get_core_client", client)
    return signals


async def seen_pattern(session_factory: async_sessionmaker[AsyncSession]) -> None:
    now = datetime.now(UTC)
    await save_templates(
        session_factory,
        [(("RITESYNC", ENV, "ritesync-loader", TID), TemplateRecord(TEMPLATE, now, now, 3))],
    )


async def new_error_candidate(session_factory: async_sessionmaker[AsyncSession]) -> str:
    """A new-error-type candidate as the consumer saves it; returns its id."""
    now = datetime.now(UTC)
    cid = uuid.uuid4().hex[:26].upper()
    async with session_factory() as session:
        session.add(
            DetectionCandidate(
                id=cid,
                product="RITESYNC",
                environment=ENV,
                kind="new_error_type",
                component="ritesync-loader",
                group_key="anomaly:ritesync-loader:1",
                first_seen=now,
                last_seen=now,
                persisted_minutes=0,
                body={"details": {"template": TEMPLATE, "template_id": TID}},
                status="incident",
                workflow_id="detect:RITESYNC:LOCAL_STACK:anomaly:ritesync-loader:1",
                raised_at=now,
            )
        )
        await session.commit()
    return cid


async def is_muted(session_factory: async_sessionmaker[AsyncSession]) -> bool:
    async with session_factory() as session:
        row = await session.scalar(select(LogTemplate).where(LogTemplate.template_id == TID))
        assert row is not None
        return row.muted_at is not None


async def test_muting_from_a_suspected_incident_mutes_its_pattern_and_dismisses_it(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    core: _Core,
) -> None:
    await seen_pattern(session_factory)
    cid = await new_error_candidate(session_factory)
    incident_id, _ = await raise_incident(
        session_factory, suspected=True, entity="ritesync-loader", candidate_ids=[cid]
    )
    headers = await auth_headers(db_client)

    resp = await db_client.post(
        f"/api/v1/incidents/{incident_id}:mute-errors",
        json={"reason": "Logged on every deploy, not a fault"},
        headers=headers,
    )

    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["dismissed"] is True
    assert [(p["template_id"], p["template"]) for p in data["patterns"]] == [(TID, TEMPLATE)]
    assert await is_muted(session_factory)
    assert [name for name, _ in core.sent] == ["dismiss"]
    assert core.sent[0][1].reason == "Logged on every deploy, not a fault"
    assert await audit_count(session_factory, "ERROR_PATTERN_MUTED") == 1
    async with session_factory() as session:
        assert await muted_patterns(session) == {("RITESYNC", ENV, "ritesync-loader", TID)}


async def test_an_incident_not_raised_by_a_new_error_has_nothing_to_mute(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    incident_id, _ = await raise_incident(session_factory)
    resp = await db_client.post(
        f"/api/v1/incidents/{incident_id}:mute-errors",
        json={"reason": "Not a fault"},
        headers=await auth_headers(db_client),
    )
    assert resp.status_code == 409
    assert resp.json()["error"]["code"] == "NO_ERROR_PATTERN"


async def test_a_pattern_is_muted_and_unmuted_from_log_patterns(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await seen_pattern(session_factory)
    body = {
        "product": "RITESYNC",
        "environment": ENV,
        "component": "ritesync-loader",
        "template_id": TID,
        "reason": "Bots probing old links",
    }
    secops = await auth_headers(db_client, "SecOps")
    refused = await db_client.post("/api/v1/health/patterns:mute", json=body, headers=secops)
    assert refused.status_code == 403

    headers = await auth_headers(db_client)
    muted = await db_client.post("/api/v1/health/patterns:mute", json=body, headers=headers)
    assert muted.status_code == 200, muted.text
    assert muted.json()["data"]["muted"] is True
    assert await is_muted(session_factory)
    # Muting again changes nothing and isn't audited twice.
    await db_client.post("/api/v1/health/patterns:mute", json=body, headers=headers)
    assert await audit_count(session_factory, "ERROR_PATTERN_MUTED") == 1

    unmuted = await db_client.post("/api/v1/health/patterns:unmute", json=body, headers=headers)
    assert unmuted.json()["data"]["muted"] is False
    assert not await is_muted(session_factory)
    assert await audit_count(session_factory, "ERROR_PATTERN_UNMUTED") == 1

    unknown = await db_client.post(
        "/api/v1/health/patterns:mute", json=body | {"template_id": "0" * 16}, headers=headers
    )
    assert unknown.status_code == 404
