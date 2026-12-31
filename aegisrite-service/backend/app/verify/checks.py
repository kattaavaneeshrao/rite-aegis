"""Verify's three checks, plain code with no model (Aegis v2 B6).

After the product reports an action worked, Verify waits a quiet window and then asks:

1. `rule_quiet`: has the incident's rule fired again for its entity since Verify started? Repeat
   detections join the open incident (`DETECTION_GROUPED` on its timeline), so any after the
   window opened count. This check always has an answer.
2. `probe`: does the incident's System Map box answer? It reads the latest probe result of the
   box (the signals service writes them, as `probe_status` shows Diagnose). A result from before
   the window opened says nothing about the fix, so it is "not applicable", like a box with no
   address to probe or an incident that belongs to no box.
3. `database`: for each database box the incident touches (its own, or one linked to it), are the
   figures back within baseline? The latest sample of the box (written with the read-only user,
   the same samples the System Health page judges) must answer, respond within its usual time and
   keep its sessions below the pool warning. A box with no sample since the window opened is "not
   applicable".

A check with no data is `not_applicable`, never a failure. The verdict is that no check failed.
The functions below that take facts are pure; `run_checks` reads them from the database.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.boxes import box_of, evidence_component, scope_boxes
from app.integrations.db_monitor import (
    DbThresholds,
    ratio_of,
    response_ms,
    sessions_pct,
)
from app.integrations.db_monitor import judge as judge_database
from app.integrations.maps import latest
from app.models.db_sample import DbSample
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.system_map import ComponentProbe
from app.services.db_health import thresholds as db_thresholds
from app.services.db_samples import usual_by_component

CheckKind = Literal["rule_quiet", "probe", "database"]
CheckStatus = Literal["ok", "failed", "not_applicable", "pending"]

OK: CheckStatus = "ok"
FAILED: CheckStatus = "failed"
NOT_APPLICABLE: CheckStatus = "not_applicable"
PENDING: CheckStatus = "pending"


@dataclass(frozen=True)
class Check:
    name: str
    kind: CheckKind
    status: CheckStatus
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "kind": self.kind, "status": self.status, "detail": self.detail}


def passed(checks: list[Check]) -> bool:
    """Verified when no check failed. Checks with no data do not count either way."""
    return not any(check.status == FAILED for check in checks)


def failed_checks(checks: list[Check]) -> list[Check]:
    return [check for check in checks if check.status == FAILED]


def minutes_text(seconds: int) -> str:
    """ "10 minutes", "90 seconds": the window as a sentence says it."""
    if seconds >= 120 and seconds % 60 == 0:
        return f"{seconds // 60} minutes"
    if seconds == 60:
        return "1 minute"
    return f"{seconds} seconds"


# --- 1. the rule stayed quiet ---


def rule_quiet_check(
    *, rule: str, entity: str, window_seconds: int, repeats: int, latest_at: datetime | None
) -> Check:
    name = f"Rule {rule} stayed quiet on {entity}"
    if repeats == 0:
        return Check(
            name,
            "rule_quiet",
            OK,
            f"The rule did not fire again on {entity} in the {minutes_text(window_seconds)} "
            "after the product reported the action worked",
        )
    when = f"; the latest at {latest_at:%H:%M:%S} UTC" if latest_at is not None else ""
    times = "once" if repeats == 1 else f"{repeats} times"
    return Check(
        name,
        "rule_quiet",
        FAILED,
        f"The rule fired again on {entity} {times} after the action{when}",
    )


# --- 2. the box's probe answers ---


@dataclass(frozen=True)
class ProbeFacts:
    ok: bool
    detail: str
    failures: int
    failing_since: datetime | None
    checked_at: datetime
    latency_ms: int


def probe_check(box_name: str | None, probe: ProbeFacts | None, since: datetime) -> Check:
    name = f"Probe of {box_name}" if box_name else "Probe of the incident's box"
    if box_name is None:
        return Check(
            name,
            "probe",
            NOT_APPLICABLE,
            "The incident belongs to no box on the System Map, so there is no probe to ask",
        )
    if probe is None:
        return Check(
            name, "probe", NOT_APPLICABLE, f"{box_name} has not been probed (no address to ask)"
        )
    if probe.checked_at < since:
        return Check(
            name,
            "probe",
            NOT_APPLICABLE,
            f"No probe of {box_name} since the check began (the last one was at "
            f"{probe.checked_at:%H:%M:%S} UTC)",
        )
    if probe.ok:
        return Check(
            name,
            "probe",
            OK,
            f"{box_name} answers ({probe.latency_ms} ms): {probe.detail}"[:300],
        )
    since_text = f" since {probe.failing_since:%H:%M} UTC" if probe.failing_since else ""
    return Check(
        name,
        "probe",
        FAILED,
        f"{box_name} is not answering{since_text} ({probe.failures} failed probes): {probe.detail}"[
            :300
        ],
    )


# --- 3. a database's figures are back within baseline ---


@dataclass(frozen=True)
class SampleFacts:
    at: datetime
    ok: bool
    connect_ms: int | None
    query_ms: int | None
    sessions_used: int | None
    sessions_max: int | None
    detail: str | None


def database_check(
    box_name: str,
    sample: SampleFacts | None,
    usual: int | None,
    t: DbThresholds,
    since: datetime,
) -> Check:
    name = f"Database {box_name}"
    if sample is None:
        return Check(
            name, "database", NOT_APPLICABLE, f"{box_name} has no samples to judge (not sampled)"
        )
    if sample.at < since:
        return Check(
            name,
            "database",
            NOT_APPLICABLE,
            f"No sample of {box_name} since the check began (the last one was at "
            f"{sample.at:%H:%M:%S} UTC)",
        )
    response = response_ms(sample.connect_ms, sample.query_ms)
    pct = sessions_pct(sample.sessions_used, sample.sessions_max)
    status = judge_database(ok=sample.ok, response=response, usual=usual, pct=pct, t=t)
    figures = _figures(response, usual, pct)
    if status == "ok":
        return Check(name, "database", OK, f"{box_name} is within its baseline: {figures}")
    if status == "waiting":
        return Check(name, "database", NOT_APPLICABLE, f"{box_name} has no sample to judge yet")
    if status == "down":
        why = f": {sample.detail}" if sample.detail else ""
        return Check(name, "database", FAILED, f"{box_name} is not answering{why}"[:300])
    if status == "slow":
        ratio = ratio_of(response, usual)
        times = f" (about {round(ratio)} times)" if ratio else ""
        return Check(
            name, "database", FAILED, f"{box_name} is still slower than usual{times}: {figures}"
        )
    return Check(
        name, "database", FAILED, f"{box_name} is still using most of its connections: {figures}"
    )


def _figures(response: int | None, usual: int | None, pct: float | None) -> str:
    parts = []
    if response is not None:
        parts.append(
            f"answered in {response} ms (usual {usual} ms)"
            if usual
            else f"answered in {response} ms (no usual learned yet)"
        )
    if pct is not None:
        parts.append(f"{pct:g}% of its sessions in use")
    return ", ".join(parts) or "no timings"


# --- reading the facts ---


async def _repeats(
    session: AsyncSession, incident_id: uuid.UUID, start_seq: int
) -> tuple[int, Any]:
    row = (
        await session.execute(
            select(func.count(), func.max(IncidentEvent.occurred_at)).where(
                IncidentEvent.incident_id == incident_id,
                IncidentEvent.type == "DETECTION_GROUPED",
                IncidentEvent.seq > start_seq,
            )
        )
    ).one()
    return int(row[0]), row[1]


@dataclass(frozen=True)
class Boxes:
    """The System Map boxes an incident's checks look at."""

    own: dict[str, Any] | None
    databases: list[dict[str, str]]


async def boxes_of(session: AsyncSession, incident: Incident) -> Boxes:
    """The incident's own box, and the database boxes it touches (its own, or linked to it)."""
    version = await latest(session, incident.environment_id)
    body: dict[str, Any] = dict(version.body) if version is not None else {}
    component = evidence_component(incident.diagnostic_pack)
    return Boxes(
        own=box_of(body, component=component, rule=incident.rule_id),
        databases=[
            entry
            for entry in scope_boxes(body, component=component, rule=incident.rule_id)
            if entry["kind"] == "database"
        ],
    )


async def pending_checks(
    session: AsyncSession, incident: Incident, *, window_seconds: int
) -> list[Check]:
    """The checks that will run, each `pending`, so the console can show them while the window
    is open. Same names and order as `run_checks`."""
    boxes = await boxes_of(session, incident)
    waiting = f"Waiting for the {minutes_text(window_seconds)} window to end"
    checks = [
        Check(
            f"Rule {incident.rule_id} stayed quiet on {incident.entity}",
            "rule_quiet",
            PENDING,
            waiting,
        ),
        Check(
            f"Probe of {boxes.own['name']}" if boxes.own else "Probe of the incident's box",
            "probe",
            PENDING,
            waiting,
        ),
    ]
    checks += [
        Check(f"Database {entry['name']}", "database", PENDING, waiting)
        for entry in boxes.databases
    ]
    return checks


async def run_checks(
    session: AsyncSession,
    incident: Incident,
    *,
    start_seq: int,
    started_at: datetime,
    window_seconds: int,
    now: datetime | None = None,
) -> list[Check]:
    """The checks for the incident, in the order they are shown."""
    now = now or datetime.now(UTC)
    repeats, latest_at = await _repeats(session, incident.id, start_seq)
    checks = [
        rule_quiet_check(
            rule=incident.rule_id,
            entity=incident.entity,
            window_seconds=window_seconds,
            repeats=repeats,
            latest_at=latest_at,
        )
    ]
    boxes = await boxes_of(session, incident)

    probe: ComponentProbe | None = None
    if boxes.own is not None:
        probe = await session.scalar(
            select(ComponentProbe).where(
                ComponentProbe.environment_id == incident.environment_id,
                ComponentProbe.component_id == str(boxes.own["id"]),
            )
        )
    checks.append(
        probe_check(
            str(boxes.own["name"]) if boxes.own is not None else None,
            ProbeFacts(
                ok=probe.ok,
                detail=probe.detail,
                failures=probe.failures,
                failing_since=probe.failing_since,
                checked_at=probe.checked_at,
                latency_ms=probe.latency_ms,
            )
            if probe is not None
            else None,
            started_at,
        )
    )

    if boxes.databases:
        usual = await usual_by_component(
            session, now, product=incident.product, environment=incident.environment
        )
        t = db_thresholds()
        for entry in boxes.databases:
            sample = await session.scalar(
                select(DbSample)
                .where(
                    DbSample.product == incident.product,
                    DbSample.environment == incident.environment,
                    DbSample.component_id == entry["box_id"],
                )
                .order_by(DbSample.at.desc())
                .limit(1)
            )
            checks.append(
                database_check(
                    entry["name"],
                    SampleFacts(
                        at=sample.at,
                        ok=sample.ok,
                        connect_ms=sample.connect_ms,
                        query_ms=sample.query_ms,
                        sessions_used=sample.sessions_used,
                        sessions_max=sample.sessions_max,
                        detail=sample.detail,
                    )
                    if sample is not None
                    else None,
                    usual.get((incident.environment, entry["box_id"])),
                    t,
                    started_at,
                )
            )
    return checks
