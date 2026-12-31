"""GET /api/v1/sdlc/work-context/{incident_id}: what the SDLC service reads before it plans.

Read-only, signed like every call the service makes, served only for an incident waiting for a code
fix (or with an approved code-fix approval), and redacted.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.approval import Approval
from app.models.audit import AuditBlock
from app.models.decision import ActionDecision
from app.models.incident import Incident
from app.models.solution import IncidentSolution
from tests.incident_helpers import raise_incident
from tests.sdlc_helpers import (  # noqa: F401  (the fixtures)
    SdlcClient,
    Signing,
    StaticJwksSource,
    gateways,
    jwks_source,
    sdlc,
    signing,
)

pytestmark = pytest.mark.usefixtures("seeded_catalog")

NOW = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)
SECRET = "Hunter2Secret!"
EVIDENCE = [
    {
        "time": "2026-11-03T08:59:01Z",
        "level": "ERROR",
        "component": "loader",
        "line": "BIP call failed: 502",
    },
    {
        "time": "2026-11-03T08:59:02Z",
        "level": "ERROR",
        "component": "loader",
        "line": f"retry with password={SECRET} for AKIAIOSFODNN7EXAMPLE",
    },
]


def code_of(response: httpx.Response) -> str:
    return str(response.json()["error"]["code"])


async def waiting(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    status: str = "AWAITING_CODE_FIX",
    evidence: list[dict[str, Any]] | None = None,
) -> tuple[str, str]:
    """An incident, in `status`, with evidence. Returns its id and its key."""
    incident_id, _ = await raise_incident(session_factory)
    async with session_factory() as session:
        await session.execute(
            update(Incident)
            .where(Incident.id == uuid.UUID(incident_id))
            .values(
                status=status,
                title=f"Extraction fails: password={SECRET}",
                diagnostic_pack={"evidence": EVIDENCE if evidence is None else evidence},
            )
        )
        await session.commit()
        key = await session.get(Incident, uuid.UUID(incident_id))
        assert key is not None
        return incident_id, key.incident_key


async def solution(
    session_factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    version: int,
    *,
    cause: str,
    rejected: bool = False,
) -> uuid.UUID:
    row = IncidentSolution(
        id=uuid.uuid4(),
        incident_id=uuid.UUID(incident_id),
        version=version,
        source="agent",
        cause=cause,
        steps=["Read the loader's retry code", f"Do not log password={SECRET}"],
        risks=["The retry loop is shared"],
        confidence=0.8,
        citations=[],
        recommended_plan=[],
        validation=[],
        thin_evidence=False,
        rejected=rejected,
        path="straight",
        latency_ms=10,
    )
    async with session_factory() as session:
        session.add(row)
        await session.commit()
    return row.id


async def proposal(
    session_factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    seq: int,
    *,
    kind: str | None = "code_change_needed",
    code_change: str | None = "The retry loop in loader/extract.py never backs off.",
    round_: int = 1,
) -> uuid.UUID:
    row = ActionDecision(
        id=uuid.uuid4(),
        incident_id=uuid.UUID(incident_id),
        decision_seq=seq,
        agent_key="planning",
        entity="STG_O2C_ORDERS",
        phase="proposal",
        outcome="NO_ACTION",
        check_no=0,
        reason="code_change_needed",
        policy_version="test",
        evaluated_at=NOW + timedelta(minutes=seq),
        latency_ms=5,
        plan_kind=kind,
        code_change=code_change,
        round=round_,
    )
    async with session_factory() as session:
        session.add(row)
        await session.commit()
    return row.id


async def approval(
    session_factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    decision_id: uuid.UUID,
    *,
    state: str = "approved",
) -> uuid.UUID:
    decided = state in ("approved", "rejected")
    row = Approval(
        id=uuid.uuid4(),
        incident_id=uuid.UUID(incident_id),
        decision_id=decision_id,
        product="RITESYNC",
        environment="LOCAL_STACK",
        action_code="CODE",
        entity="STG_O2C_ORDERS",
        parameters={},
        preview={},
        gate_check=7,
        gate_reason="needs_approval",
        requested_by="operator@aegis.test",
        requested_at=NOW,
        state=state,
        decided_by="approver@aegis.test" if decided else None,
        decided_at=NOW if state != "pending" else None,
        decision_reason="Looks right to me" if decided else None,
        escalate_at=NOW + timedelta(hours=1),
        expires_at=NOW + timedelta(hours=2),
        workflow_id=f"approval:{uuid.uuid4()}",
    )
    async with session_factory() as session:
        session.add(row)
        await session.commit()
    return row.id


async def test_an_incident_waiting_for_a_code_fix_gives_its_context(
    sdlc: SdlcClient,
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    incident_id, key = await waiting(session_factory)
    await solution(session_factory, incident_id, 1, cause="Old cause", rejected=True)
    await solution(session_factory, incident_id, 2, cause="The retry loop never backs off")
    diagnosis_id = await solution(
        session_factory, incident_id, 3, cause="Newest but rejected", rejected=True
    )
    plan_id = await proposal(session_factory, incident_id, 1, code_change="First idea", round_=1)
    latest_plan_id = await proposal(session_factory, incident_id, 2, round_=2)
    await proposal(session_factory, incident_id, 3, kind="no_plan", code_change=None, round_=3)

    response = await sdlc.context(key)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True and body["error"] is None
    data = body["data"]
    assert data["incident"]["id"] == incident_id and data["incident"]["key"] == key
    assert (data["incident"]["product"], data["incident"]["environment"]) == (
        "RITESYNC",
        "LOCAL_STACK",
    )
    assert (
        data["incident"]["status"] == "AWAITING_CODE_FIX" and data["incident"]["rule_id"] == "F01"
    )
    assert (
        data["diagnosis"]["version"] == 2
        and data["diagnosis"]["cause"] == "The retry loop never backs off"
    )
    assert data["diagnosis"]["id"] != str(diagnosis_id) and data["diagnosis"]["confidence"] == 0.8
    assert data["plan"]["id"] == str(latest_plan_id) != str(plan_id)
    assert data["plan"]["round"] == 2 and data["plan"]["plan_kind"] == "code_change_needed"
    assert data["plan"]["code_change"] == "The retry loop in loader/extract.py never backs off."
    assert data["approval"] is None
    assert data["evidence"][0] == "2026-11-03T08:59:01Z ERROR loader: BIP call failed: 502"
    assert data["evidence_truncated"] is False


async def test_it_is_found_by_its_uuid_too(
    sdlc: SdlcClient,
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    incident_id, key = await waiting(session_factory)
    by_id = await sdlc.context(incident_id)
    assert by_id.status_code == 200 and by_id.json()["data"]["incident"]["key"] == key


async def test_secrets_are_redacted_in_everything_it_sends(
    sdlc: SdlcClient,
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    incident_id, key = await waiting(session_factory)
    await solution(
        session_factory, incident_id, 1, cause=f"Leaks password={SECRET} in the retry log"
    )
    await proposal(session_factory, incident_id, 1, code_change=f"Stop logging password={SECRET}")
    response = await sdlc.context(key)
    assert response.status_code == 200
    assert SECRET not in response.text and "AKIAIOSFODNN7EXAMPLE" not in response.text
    assert "[REDACTED" in response.text
    assert "BIP call failed: 502" in response.text


async def test_only_the_latest_hundred_evidence_lines_are_sent_each_cut_to_a_thousand_characters(
    sdlc: SdlcClient,
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    lines = [
        {
            "time": f"t{n}",
            "level": "ERROR",
            "component": "c",
            "line": "x" * 3000 if n == 150 else f"line {n}",
        }
        for n in range(160)
    ]
    incident_id, key = await waiting(session_factory, evidence=lines)
    data = (await sdlc.context(key)).json()["data"]
    assert len(data["evidence"]) == 100 and data["evidence_truncated"] is True
    assert data["evidence"][0].endswith("line 60") and data["evidence"][-1].endswith("line 159")
    assert max(len(line) for line in data["evidence"]) == 1000


async def test_an_incident_with_no_evidence_diagnosis_or_plan_still_answers(
    sdlc: SdlcClient,
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    _, key = await waiting(session_factory, evidence=[])
    data = (await sdlc.context(key)).json()["data"]
    assert data["evidence"] == [] and data["diagnosis"] is None and data["plan"] is None


@pytest.mark.parametrize(
    "status",
    [
        "OPEN",
        "SUSPECTED",
        "HELD",
        "AWAITING_APPROVAL",
        "EXECUTING",
        "VERIFYING",
        "RESOLVED",
        "CLOSED",
    ],
)
async def test_an_incident_not_waiting_for_a_code_fix_is_409(
    sdlc: SdlcClient,
    session_factory: async_sessionmaker[AsyncSession],
    status: str,  # noqa: F811
) -> None:
    _, key = await waiting(session_factory, status=status)
    response = await sdlc.context(key)
    assert response.status_code == 409 and code_of(response) == "not_awaiting_code_fix"
    assert SECRET not in response.text


async def test_an_incident_with_an_approved_code_fix_approval_is_served_in_any_state(
    sdlc: SdlcClient,
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    incident_id, key = await waiting(session_factory, status="EXECUTING")
    decision_id = await proposal(session_factory, incident_id, 1)
    approval_id = await approval(session_factory, incident_id, decision_id)
    response = await sdlc.context(key)
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["approval"] == {
        "id": str(approval_id),
        "state": "approved",
        "decided_by": "approver@aegis.test",
        "requested_by": "operator@aegis.test",
    }
    assert data["plan"]["id"] == str(decision_id)


@pytest.mark.parametrize("state", ["pending", "rejected", "expired", "cancelled"])
async def test_an_approval_that_is_not_approved_does_not_open_an_incident_in_another_state(
    sdlc: SdlcClient,
    session_factory: async_sessionmaker[AsyncSession],
    state: str,  # noqa: F811
) -> None:
    incident_id, key = await waiting(session_factory, status="HELD")
    await approval(
        session_factory, incident_id, await proposal(session_factory, incident_id, 1), state=state
    )
    assert (await sdlc.context(key)).status_code == 409


async def test_an_approval_for_an_action_plan_is_not_a_code_fix_approval(
    sdlc: SdlcClient,
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    incident_id, key = await waiting(session_factory, status="EXECUTING")
    decision_id = await proposal(
        session_factory, incident_id, 1, kind="action_plan", code_change=None
    )
    await approval(session_factory, incident_id, decision_id)
    assert (await sdlc.context(key)).status_code == 409


@pytest.mark.parametrize(
    "ref",
    [
        "INC-NOT-THERE",
        str(uuid.uuid4()),
        "../../etc/passwd",
        "a b",
        "x" * 65,
        "%00",
        "1;drop table incidents",
        "ÿ",
    ],
)
async def test_an_unknown_or_odd_id_is_404(sdlc: SdlcClient, ref: str) -> None:  # noqa: F811
    response = await sdlc.call("GET", f"/api/v1/sdlc/work-context/{ref}")
    assert response.status_code in (404,) and (
        response.json()["error"]["code"] in ("not_found", "NOT_FOUND")
    )


async def test_it_needs_the_services_token_and_is_read_only(
    sdlc: SdlcClient,
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    incident_id, key = await waiting(session_factory)
    assert (await sdlc.context(key, sign=False)).status_code == 401
    other = Signing()  # another key pair: the service's key set does not hold it
    assert (await sdlc.context(key, token=other.token(b""))).status_code == 401
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = await sdlc.call(method, f"/api/v1/sdlc/work-context/{key}")
        assert response.status_code == 405
    # nothing changed
    async with session_factory() as session:
        status = (
            await session.execute(
                select(Incident.status).where(Incident.id == uuid.UUID(incident_id))
            )
        ).scalar_one()
        assert status == "AWAITING_CODE_FIX"


async def test_reading_the_context_writes_nothing(
    sdlc: SdlcClient,
    session_factory: async_sessionmaker[AsyncSession],  # noqa: F811
) -> None:
    _, key = await waiting(session_factory)

    async def counts() -> tuple[int, int]:
        async with session_factory() as session:
            blocks = (await session.execute(text("select count(*) from audit_blocks"))).scalar_one()
            events = (
                await session.execute(text("select count(*) from incident_events"))
            ).scalar_one()
            return int(blocks), int(events)

    before = await counts()
    assert (await sdlc.context(key)).status_code == 200
    assert await counts() == before
    assert AuditBlock is not None  # the ledger is the model the count above reads
