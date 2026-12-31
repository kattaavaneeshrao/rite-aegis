"""A System Map component that stops answering its probe: its incident opens at once, reads
clearly, stays Open while it is down and closes by itself when it answers again."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.activities.incidents import IncidentActivities
from app.activities.remediation import RemediationActivities
from app.core.config import Settings
from app.detection.activities import detection_event
from app.detection.fallback import fallback_plan
from app.integrations.testers import ConnectionResult, ConnectionTester
from app.models.fix_history import FixHistory
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.product import Environment, Product
from app.repositories.incident_repo import IncidentFilters, IncidentRepository
from app.schemas.signals import Candidate
from app.services.app_settings import AppOverrides
from app.signals.probes import Probes, ProbeTarget, Recovery, probe_targets, save_probes
from app.signals.recovery import close_recovered, duration_text, recovery_text
from app.workflows import lifecycle
from app.workflows.types import (
    CloseIncidentRequest,
    CloseRequest,
    Detection,
    ProposeRequest,
    RepeatRequest,
)
from tests.fakes import OracleGate, run_activity
from tests.incident_helpers import load_incident

FAIL = ConnectionResult(False, "connection refused", 120)
OK = ConnectionResult(True, "Reached the port", 80)
T0 = datetime(2026, 11, 13, 9, 0, tzinfo=UTC)
NAME = "BidRite Postgres (agents)"


def pg_target(env_id: uuid.UUID) -> ProbeTarget:
    body = {
        "components": [
            {
                "id": "map-bidrite-postgres",
                "type": "database",
                "name": NAME,
                "x": 1,
                "y": 1,
                "values": {"engine": "PostgreSQL", "host": "db.bidrite.example", "port": 5432},
            }
        ]
    }
    [target] = probe_targets("RITESYNC", "LOCAL_STACK", env_id, body)
    return target


def probes(failures: int = 1) -> Probes:
    return Probes(
        ConnectionTester(), failures_before_incident=failures, persist_minutes=10, group_minutes=30
    )


def detection_of(candidate: Candidate) -> Detection:
    plan = fallback_plan(candidate, persist_minutes=10)
    event = detection_event(candidate, plan, "unavailable")
    return Detection(
        event_id=event.event_id,
        product=event.product,
        environment=event.environment,
        rule=event.rule_id,
        entity=event.entity,
        summary=event.summary,
        diagnostic_pack=event.diagnostic_pack
        | {"evidence": [e.model_dump(mode="json") for e in event.evidence]},
        occurred_at=(event.occurred_at or T0).isoformat(),
        actor="detections",
        actor_type="system",
        classification=event.classification,
        decided_by=event.decided_by,
        priority=event.priority,
        candidate_ids=event.candidate_ids,
    )


async def an_environment(session_factory: async_sessionmaker[AsyncSession]) -> uuid.UUID:
    async with session_factory() as session:
        env = (
            await session.execute(
                select(Environment)
                .join(Product, Product.id == Environment.product_id)
                .where(Product.key == "RITESYNC", Environment.key == "LOCAL_STACK")
            )
        ).scalar_one()
        return env.id


async def open_down_incident(
    session_factory: async_sessionmaker[AsyncSession], target: ProbeTarget, at: datetime
) -> tuple[str, Probes]:
    p = probes()
    p.set_targets([target])
    _, candidate = p.record(target, FAIL, at)
    assert candidate is not None
    ref = await run_activity(
        IncidentActivities(session_factory).create_incident, detection_of(candidate)
    )
    assert ref.incident_id is not None
    return ref.incident_id, p


# --- opens at once, with clear words ---


def test_the_first_failed_probe_raises_it_and_the_setting_can_delay_it() -> None:
    target = pg_target(uuid.uuid4())
    now = probes()
    now.set_targets([target])
    assert now.record(target, FAIL, T0)[1] is not None

    later = probes(failures=3)
    later.set_targets([target])
    raised = [later.record(target, FAIL, T0 + timedelta(minutes=n))[1] for n in range(3)]
    assert [c is not None for c in raised] == [False, False, True]


def test_the_default_is_one_failure() -> None:
    assert Settings.model_fields["probe_failures_before_incident"].default == 1


async def test_it_opens_open_with_a_clear_title_and_summary(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    target = pg_target(await an_environment(session_factory))
    incident_id, _ = await open_down_incident(session_factory, target, T0)
    incident = await load_incident(session_factory, incident_id)
    assert incident.status == "OPEN"
    assert incident.title == f"{NAME} is down"
    assert "map-" not in incident.title and "Unclassified" not in incident.title
    assert incident.summary == (
        f"{NAME} (database, db.bidrite.example:5432) stopped answering at 09:00 UTC: "
        "connection refused"
    )
    assert incident.diagnostic_pack["probe"]["kind"] == "component_down"
    assert incident.diagnostic_pack["probe"]["name"] == NAME


async def test_it_stays_open_with_no_automatic_action_and_the_list_counts_it(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    target = pg_target(await an_environment(session_factory))
    incident_id, _ = await open_down_incident(session_factory, target, T0)

    activities = RemediationActivities(session_factory, OracleGate().gate)
    await run_activity(
        activities.propose_action, ProposeRequest(incident_id=incident_id, decision_seq=1)
    )
    incident = await load_incident(session_factory, incident_id)
    assert incident.status == "OPEN"  # not LOGGED_ONLY while the component is down
    assert incident.outcome != "pending"
    async with session_factory() as session:
        rows = await IncidentRepository(session).list_incidents(IncidentFilters(state="open"))
    assert incident_id in [str(row[0].id) for row in rows]


def test_only_a_component_down_incident_is_kept_open() -> None:
    assert lifecycle.incident_state_for("NO_ACTION", component_down=True) == "OPEN"
    assert lifecycle.incident_state_for("SHADOW", component_down=True) == "OPEN"
    assert lifecycle.incident_state_for("HOLD", component_down=True) == "HELD"
    assert lifecycle.incident_state_for("NO_ACTION") == "LOGGED_ONLY"
    assert lifecycle.is_component_down({"probe": {"kind": "component_down"}})
    assert not lifecycle.is_component_down({})


async def test_repeated_failures_update_the_same_incident(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    target = pg_target(await an_environment(session_factory))
    incident_id, p = await open_down_incident(session_factory, target, T0)
    assert p.record(target, FAIL, T0 + timedelta(minutes=1))[1] is None  # quiet until persist
    again = p.record(target, FAIL, T0 + timedelta(minutes=11))[1]
    assert again is not None
    added = await run_activity(
        IncidentActivities(session_factory).record_repeat,
        RepeatRequest(incident_id=incident_id, detection=detection_of(again)),
    )
    assert added is True
    assert (await load_incident(session_factory, incident_id)).detection_count == 2
    async with session_factory() as session:
        assert len(list((await session.execute(select(Incident))).scalars())) == 1


# --- closes when it answers again ---


def test_the_recovery_line() -> None:
    assert duration_text(252) == "4m 12s"
    assert duration_text(9) == "9s"
    assert duration_text(3780) == "1h 03m"
    assert recovery_text(NAME, 252) == f"{NAME} answers again (down for 4m 12s)"


async def test_recovery_closes_the_incident_and_a_later_outage_is_a_new_one(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    target = pg_target(await an_environment(session_factory))
    incident_id, p = await open_down_incident(session_factory, target, T0)
    signalled: list[CloseRequest] = []

    async def signal(incident: Incident, request: CloseRequest) -> None:
        signalled.append(request)
        # What the incident workflow does with the signal.
        await run_activity(
            IncidentActivities(session_factory).close_incident,
            CloseIncidentRequest(
                incident_id=str(incident.id),
                close_reason="fault_cleared" if request.recovered else "closed_by_user",
                actor=request.actor,
                actor_type=request.actor_type,
                reason=request.reason,
                recovered=request.recovered,
                down_seconds=request.down_seconds,
            ),
        )

    recovery = Recovery(target, T0, T0 + timedelta(seconds=252))
    assert await close_recovered(session_factory, [recovery], signal) == []
    assert len(signalled) == 1

    incident = await load_incident(session_factory, incident_id)
    assert (incident.status, incident.close_reason) == ("CLOSED", "fault_cleared")
    async with session_factory() as session:
        closed = (
            await session.execute(
                select(IncidentEvent).where(
                    IncidentEvent.incident_id == uuid.UUID(incident_id),
                    IncidentEvent.type == "CLOSED",
                )
            )
        ).scalar_one()
        record = (await session.execute(select(FixHistory))).scalar_one()
    assert closed.data["reason"] == f"{NAME} answers again (down for 4m 12s)"
    assert closed.data["recovered"] is True and closed.data["down_seconds"] == 252
    assert (record.outcome, record.category, record.review_status) == (
        "recovered_on_its_own",
        "self_cleared",
        "categorised",
    )

    # Nothing is open any more: a second recovery does nothing.
    assert await close_recovered(session_factory, [recovery], signal) == []
    assert len(signalled) == 1

    # Down again later: a new incident.
    p.record(target, OK, T0 + timedelta(minutes=5))
    _, candidate = p.record(target, FAIL, T0 + timedelta(minutes=9))
    assert candidate is not None
    ref = await run_activity(
        IncidentActivities(session_factory).create_incident,
        detection_of(candidate),
        workflow_run_id="run-2",
    )
    assert ref.incident_id not in (None, incident_id)


async def test_a_person_closed_incident_is_not_touched_by_recovery(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    target = pg_target(await an_environment(session_factory))
    incident_id, _ = await open_down_incident(session_factory, target, T0)
    await run_activity(
        IncidentActivities(session_factory).close_incident,
        CloseIncidentRequest(incident_id, "closed_by_user", "op@aegis.test", "user", "Checked"),
    )

    async def signal(incident: Incident, request: CloseRequest) -> None:
        raise AssertionError("nothing is open to close")

    recovery = Recovery(target, T0, T0 + timedelta(seconds=60))
    assert await close_recovered(session_factory, [recovery], signal) == []
    assert (await load_incident(session_factory, incident_id)).close_reason == "closed_by_user"


async def test_a_signal_that_fails_is_tried_again(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    target = pg_target(await an_environment(session_factory))
    await open_down_incident(session_factory, target, T0)

    async def broken(incident: Incident, request: CloseRequest) -> None:
        raise ConnectionError("Core is down")

    recovery = Recovery(target, T0, T0 + timedelta(seconds=60))
    assert await close_recovered(session_factory, [recovery], broken) == [recovery]


async def test_the_stored_probe_row_tells_recovery_even_after_a_restart(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    target = pg_target(await an_environment(session_factory))
    p = probes()
    p.set_targets([target])
    now = datetime.now(UTC)
    down, _ = p.record(target, FAIL, now)
    assert await save_probes(session_factory, [down]) == []
    # A restart while it is down: memory forgets, the row remembers since when.
    q = probes()
    q.set_targets([target])
    still, _ = q.record(target, FAIL, now + timedelta(seconds=30))
    assert await save_probes(session_factory, [still]) == []
    up, _ = q.record(target, OK, now + timedelta(seconds=90))
    [recovered] = await save_probes(session_factory, [up])
    assert recovered.down_since == now and recovered.down_seconds == 90
    # Answering again and again is not a recovery.
    up2, _ = q.record(target, OK, now + timedelta(seconds=150))
    assert await save_probes(session_factory, [up2]) == []


def test_a_per_application_setting_raised_to_three_delays_it() -> None:
    target = pg_target(uuid.uuid4())
    p = probes()
    p.set_overrides(AppOverrides({("RITESYNC", "", "probe_failures_before_incident"): 3}))
    p.set_targets([target])
    raised = [p.record(target, FAIL, T0 + timedelta(minutes=n))[1] for n in range(3)]
    assert [c is not None for c in raised] == [False, False, True]


async def test_the_screen_title_is_the_clear_one_and_a_diagnosis_does_not_replace_it(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    target = pg_target(await an_environment(session_factory))
    incident_id, _ = await open_down_incident(session_factory, target, T0)
    incident = await load_incident(session_factory, incident_id)
    assert incident.display_title == f"{NAME} is down"
    assert incident.title == f"{NAME} is down"
