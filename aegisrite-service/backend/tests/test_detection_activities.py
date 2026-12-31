"""The candidates consumer and DetectionWorkflow's activities against PostgreSQL (story 08).

Core is replaced by recorders: the incident workflow start by RecordingStarter, the detection
workflow start by a list.
"""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.errors import AppError
from app.detection.activities import DetectionActivities
from app.detection.consumer import candidate_status, handle_candidate_message
from app.detection.types import AgentVerdict, CandidateRef, DecideRequest, DetectionInput
from app.models.agent import Agent, AgentControl
from app.models.audit import AuditBlock
from app.models.detection import DetectionCandidate, DetectionDecision
from app.services.audit_service import verify_chain_integrity
from app.services.event_bus import PoisonMessageError
from app.workflows import lifecycle
from tests.fakes import RecordingStarter, run_activity
from tests.incident_helpers import audit_count, set_detection_mode

# Relative to now: the decision's latency is measured against the wall clock, so a fixed date
# eventually exceeds the latency_ms column (32-bit) and fails the write.
T0 = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=1)
NOT_DEPLOYED = AgentVerdict(available=False, reason="not deployed")


def candidate_json(n: int = 1, **changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": f"01JA9Z00000000000000000{n:03d}",
        "product": "RITESYNC",
        "environment": "LOCAL_STACK",
        "kind": "rule_match",
        "rule_code": "F01",
        "match": "full",
        "component": "ritesync-loader",
        "entity": "STG_O2C_ORDERS",
        "group_key": "F01:STG_O2C_ORDERS",
        "first_seen": T0.isoformat(),
        "last_seen": T0.isoformat(),
        "count": 1,
        "evidence": [
            {
                "signal_id": f"01JA9Z00000000000000001{n:03d}",
                "time": T0.isoformat(),
                "level": "error",
                "component": "ritesync-loader",
                "request_id": "5004",
                "line": "BIP call failed: 502 Bad Gateway loading STG_O2C_ORDERS",
            }
        ],
        "raised_at": T0.isoformat(),
    }
    return body | changes


class Starts:
    """Records each Detection workflow start or signal instead of calling Core."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, CandidateRef, DetectionInput]] = []

    async def __call__(
        self, workflow_id: str, task_queue: str, ref: CandidateRef, start: DetectionInput
    ) -> None:
        self.calls.append((workflow_id, task_queue, ref, start))


async def receive(
    session_factory: async_sessionmaker[AsyncSession], body: dict[str, Any]
) -> CandidateRef:
    starts = Starts()
    await handle_candidate_message(
        json.dumps(body).encode(), session_factory=session_factory, starter=starts
    )
    return starts.calls[0][2]


async def decide(
    session_factory: async_sessionmaker[AsyncSession],
    ref: CandidateRef,
    starter: RecordingStarter,
) -> Any:
    activities = DetectionActivities(session_factory, starter)
    return await run_activity(
        activities.apply_decision,
        DecideRequest(candidate=ref, verdict=NOT_DEPLOYED),
        workflow_id=lifecycle.detection_workflow_id(ref.product, ref.environment, ref.group_key),
    )


async def decision_of(
    session_factory: async_sessionmaker[AsyncSession], candidate_id: str
) -> DetectionDecision:
    async with session_factory() as session:
        return (
            await session.execute(
                select(DetectionDecision).where(DetectionDecision.candidate_id == candidate_id)
            )
        ).scalar_one()


async def test_a_candidate_is_recorded_once_and_its_group_workflow_started(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    starts = Starts()
    raw = json.dumps(candidate_json()).encode()
    await handle_candidate_message(raw, session_factory=session_factory, starter=starts)
    await handle_candidate_message(raw, session_factory=session_factory, starter=starts)

    async with session_factory() as session:
        [row] = (await session.execute(select(DetectionCandidate))).scalars().all()
    assert (row.kind, row.rule_code, row.match, row.status) == (
        "rule_match",
        "F01",
        "full",
        "pending",
    )
    assert row.workflow_id == "detect:RITESYNC:LOCAL_STACK:F01:STG_O2C_ORDERS"
    assert row.body["evidence"][0]["request_id"] == "5004"

    # Redelivered: one record and one audit block, but the workflow is asked both times (it
    # uses the running one).
    assert await audit_count(session_factory, "CANDIDATE_RAISED") == 1
    assert len(starts.calls) == 2
    workflow_id, queue, ref, start = starts.calls[0]
    assert (workflow_id, queue) == (row.workflow_id, "ritesync.detection")
    assert ref == CandidateRef(row.id, "RITESYNC", "LOCAL_STACK", "F01:STG_O2C_ORDERS")
    assert start.agent_timeout_seconds > 0 and start.idle_seconds > 0

    async with session_factory() as session:
        block = (
            await session.execute(
                select(AuditBlock).where(AuditBlock.event_type == "CANDIDATE_RAISED")
            )
        ).scalar_one()
    assert block.target_id == row.id
    assert block.payload["signal_ids"] == ["01JA9Z00000000000000001001"]


async def test_a_message_that_is_not_a_candidate_is_poison(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    with pytest.raises(PoisonMessageError):
        await handle_candidate_message(b"{not json", session_factory=session_factory)
    with pytest.raises(PoisonMessageError):
        await handle_candidate_message(
            json.dumps({"id": "x"}).encode(), session_factory=session_factory
        )


async def test_an_exact_f01_match_opens_the_f01_incident_through_the_intake(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    ref = await receive(session_factory, candidate_json())
    starter = RecordingStarter()

    result = await decide(session_factory, ref, starter)

    assert (result.outcome, result.decided_by) == ("known_fault", "fallback")
    assert result.incident_workflow_id == "incident:RITESYNC:LOCAL_STACK:F01:STG_O2C_ORDERS"
    [(workflow_id, queue, detection)] = starter.calls
    assert (workflow_id, queue) == (result.incident_workflow_id, "ritesync.incidents")
    assert (detection.rule, detection.entity, detection.event_id) == (
        "F01",
        "STG_O2C_ORDERS",
        ref.candidate_id,
    )
    assert (detection.decided_by, detection.candidate_ids) == ("fallback", [ref.candidate_id])
    assert detection.diagnostic_pack["evidence"][0]["request_id"] == "5004"

    decision = await decision_of(session_factory, ref.candidate_id)
    assert (decision.outcome, decision.decided_by, decision.fallback_reason) == (
        "known_fault",
        "fallback",
        "not deployed",
    )
    assert decision.workflow_id == "detect:RITESYNC:LOCAL_STACK:F01:STG_O2C_ORDERS"
    assert await candidate_status(session_factory, ref.candidate_id) == "incident"
    assert await audit_count(session_factory, "DETECTION_DECIDED") == 1
    async with session_factory() as session:
        chain = list(
            (
                await session.execute(select(AuditBlock).order_by(AuditBlock.sequence_number))
            ).scalars()
        )
    assert verify_chain_integrity(chain).valid


async def test_deciding_again_returns_the_recorded_decision(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    ref = await receive(session_factory, candidate_json())
    starter = RecordingStarter()
    first = await decide(session_factory, ref, starter)

    again = await decide(session_factory, ref, starter)

    assert again == first
    assert len(starter.calls) == 1
    assert await audit_count(session_factory, "DETECTION_DECIDED") == 1


async def test_a_partial_match_waits(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    ref = await receive(session_factory, candidate_json(match="partial"))
    starter = RecordingStarter()

    result = await decide(session_factory, ref, starter)

    assert result.outcome == "pending"
    assert starter.calls == []
    assert await candidate_status(session_factory, ref.candidate_id) == "pending"
    assert (await decision_of(session_factory, ref.candidate_id)).outcome == "pending"


async def test_a_lasting_anomaly_opens_an_unclassified_incident_at_its_impact_priority(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    body = candidate_json(
        kind="rate_spike",
        rule_code=None,
        match=None,
        entity=None,
        group_key="anomaly:ritesync-loader:1",
        persisted_minutes=10,
        details={"errors_per_minute": 42, "baseline_per_minute": 1.5},
    )
    ref = await receive(session_factory, body)
    starter = RecordingStarter()

    result = await decide(session_factory, ref, starter)

    assert result.outcome == "new_anomaly"
    [(_, _, detection)] = starter.calls
    assert (detection.rule, detection.entity, detection.priority) == (
        "U01",
        "ritesync-loader",
        "MEDIUM",
    )
    assert detection.classification == "new_anomaly"
    decision = await decision_of(session_factory, ref.candidate_id)
    assert (decision.rule_code, decision.priority) == ("U01", "MEDIUM")


async def test_a_rule_the_intake_does_not_know_is_refused_not_retried(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    ref = await receive(session_factory, candidate_json(rule_code="F99", group_key="F99:X"))
    starter = RecordingStarter()

    result = await decide(session_factory, ref, starter)

    assert result.outcome == "refused"
    assert result.reason.startswith("UNKNOWN_RULE")
    assert await candidate_status(session_factory, ref.candidate_id) == "refused"


async def test_core_down_fails_the_activity_so_it_is_retried(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    ref = await receive(session_factory, candidate_json())

    with pytest.raises(AppError) as raised:
        await decide(session_factory, ref, RecordingStarter(fail=True))

    assert raised.value.code == "CORE_UNAVAILABLE"
    assert await candidate_status(session_factory, ref.candidate_id) == "pending"
    assert await audit_count(session_factory, "DETECTION_DECIDED") == 0


async def test_an_unknown_candidate_is_refused(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    ref = CandidateRef("01JA9Z0000000000000000099Z", "RITESYNC", "LOCAL_STACK", "F01:X")
    result = await decide(session_factory, ref, RecordingStarter())
    assert (result.outcome, result.reason) == ("refused", "candidate not found")


async def test_the_agent_reports_whether_it_is_paused_or_not_deployed(
    session_factory: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    ref = CandidateRef("01JA9Z00000000000000000001", "RITESYNC", "LOCAL_STACK", "F01:X")
    activities = DetectionActivities(session_factory)
    await set_detection_mode(session_factory, "off")
    assert await run_activity(activities.classify_candidate, ref) == NOT_DEPLOYED
    # In shadow or live mode it runs, unless it is paused.
    await set_detection_mode(session_factory, "shadow")

    async with session_factory() as session:
        agent = (await session.execute(select(Agent).where(Agent.key == "detect"))).scalar_one()
        session.add(
            AgentControl(
                agent_id=agent.id,
                product_id=None,
                environment_id=None,
                paused=True,
                forced_shadow=False,
                allow_list=[],
                limits={
                    "per_hour": None,
                    "per_action_entities": None,
                    "windows": [],
                    "freezes": [],
                },
                updated_by="operator@aegis.test",
            )
        )
        await session.commit()

    assert await run_activity(activities.classify_candidate, ref) == AgentVerdict(
        available=False, reason="paused"
    )


# --- story 13: storms ---------------------------------------------------------------------------


async def past_anomalies(
    session_factory: async_sessionmaker[AsyncSession], count: int, *, hours_ago: float = 0
) -> None:
    """Unclassified anomalies already decided on RITESYNC, `hours_ago` hours back."""
    decided_at = datetime.now(UTC) - timedelta(hours=hours_ago, minutes=1)
    async with session_factory() as session:
        for n in range(count):
            session.add(
                DetectionDecision(
                    candidate_id=f"01JA9Z000000000000000P{n:04d}",
                    product="RITESYNC",
                    environment="LOCAL_STACK",
                    workflow_id="detect:test",
                    decided_by="fallback",
                    outcome="new_anomaly",
                    rule_code="U01",
                    entity=f"component-{n}",
                    priority="MEDIUM",
                    reasoning="an earlier anomaly",
                    latency_ms=10,
                    shadow=False,
                    decided_at=decided_at,
                )
            )
        await session.commit()


def lasting_spike(n: int) -> dict[str, Any]:
    return candidate_json(
        n,
        kind="rate_spike",
        rule_code=None,
        match=None,
        entity=None,
        component=f"ritesync-loader-{n}",
        group_key=f"anomaly:ritesync-loader-{n}:1",
        persisted_minutes=10,
        details={"errors_per_minute": 42, "baseline_per_minute": 1.5},
    )


async def test_past_ten_anomalies_in_an_hour_each_keeps_its_own_incident_and_the_storm_sums_up(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await past_anomalies(session_factory, settings.anomaly_storm_count)
    starter = RecordingStarter()

    first = await decide(session_factory, await receive(session_factory, lasting_spike(1)), starter)
    second = await decide(
        session_factory, await receive(session_factory, lasting_spike(2)), starter
    )

    # Every error is its own incident...
    assert first.incident_workflow_id == "incident:RITESYNC:LOCAL_STACK:U01:ritesync-loader-1"
    assert second.incident_workflow_id == "incident:RITESYNC:LOCAL_STACK:U01:ritesync-loader-2"
    [(_, _, own1), (storm1_id, _, storm1), (_, _, own2), (storm2_id, _, storm2)] = starter.calls
    assert (own1.rule, own1.entity, own1.priority, own1.storm) == (
        "U01",
        "ritesync-loader-1",
        "MEDIUM",
        True,  # its "opened" notification is left to the summary's
    )
    assert (own2.rule, own2.storm) == ("U01", True)
    # ...and the product's one storm summary lists them, at HIGH.
    assert storm1_id == storm2_id == "incident:RITESYNC:LOCAL_STACK:U02:RITESYNC"
    assert (storm1.rule, storm1.entity, storm1.priority) == ("U02", "RITESYNC", None)
    assert storm1.summary.startswith("Many unknown faults on RITESYNC")
    assert storm1.event_id == f"{own1.event_id}-storm" and storm2.rule == "U02"


async def test_anomalies_older_than_the_storm_window_dont_count(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    await past_anomalies(session_factory, settings.anomaly_storm_count, hours_ago=2)
    starter = RecordingStarter()
    await decide(session_factory, await receive(session_factory, lasting_spike(1)), starter)
    [(_, _, detection)] = starter.calls
    assert (detection.rule, detection.priority, detection.storm) == ("U01", "MEDIUM", False)


async def test_a_low_impact_anomaly_opens_as_suspected(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    body = lasting_spike(1) | {"kind": "new_error_type", "details": {"template": "ORA-04031"}}
    starter = RecordingStarter()
    await decide(session_factory, await receive(session_factory, body), starter)
    [(_, _, detection)] = starter.calls
    assert (detection.rule, detection.priority, detection.suspected) == ("U01", "LOW", True)
