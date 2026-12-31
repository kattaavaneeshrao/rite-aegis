"""The security sweep (story S-01): every SECURITY_SWEEP_MINUTES, on `aegis.system`, each
environment's checks run on what Aegis already holds, and what they observe opens a finding or
updates the open one.

- The two log checks read the lines kept since the last sweep (`signal_lines`, already masked),
  at most SECURITY_LINES_PER_SWEEP at a time, from where the last one stopped.
- The database check reads what the signals service found with each database box's probe
  (`component_probes.writes`): this process never signs in to a product's database.
- The settings check reads the saved System Map.

Each check's state goes to `security_checks` for the Coverage tab. A finding only informs.
"""

import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.integrations import maps
from app.integrations.types import TYPES
from app.models.product import Environment, Product
from app.models.security import SecurityCheck, SecurityFinding, SecurityFindingEvent
from app.models.signal_state import SignalLine
from app.models.system_map import ComponentProbe
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.security.detections import (
    DATABASE_CAN_WRITE,
    RISKY_SETTINGS,
    SECRETS_IN_LOGS,
    SEVERITY_RANK,
    SIGN_IN_FAILURES,
    Observation,
    database_can_write,
    risky_settings,
    secrets_in_logs,
    sign_in_failures,
)

ACTOR = "aegis-security"


@dataclass(frozen=True)
class SweepRequest:
    # None: every registered product.
    product: str | None = None


@dataclass(frozen=True)
class CheckState:
    state: str  # running, no_source, not_checked or failed
    detail: str
    cursor: str | None = None


@dataclass
class EnvironmentSweep:
    observations: list[Observation]
    checks: dict[str, CheckState]


class SecurityActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        sign_in_failures: int,
        lines_per_sweep: int,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session_factory = session_factory
        self._threshold = sign_in_failures
        self._limit = lines_per_sweep
        self._now = now

    @activity.defn(name="security_sweep")
    async def sweep(self, request: SweepRequest) -> int:
        """Every environment's checks; the number of findings opened."""
        async with self.session_factory() as session:
            stmt = select(Environment, Product.key).join(
                Product, Product.id == Environment.product_id
            )
            if request.product:
                stmt = stmt.where(Product.key == request.product)
            environments = [(env, key) for env, key in (await session.execute(stmt)).tuples()]
        opened = 0
        for env, product in environments:
            async with self.session_factory() as session:
                found = await self.check_environment(session, product, env)
                opened += await record(session, product, env.key, found, self._now())
                await session.commit()
        return opened

    async def check_environment(
        self, session: AsyncSession, product: str, env: Environment
    ) -> EnvironmentSweep:
        checks = {
            c.detection: c
            for c in (
                await session.execute(
                    select(SecurityCheck).where(
                        SecurityCheck.product == product, SecurityCheck.environment == env.key
                    )
                )
            ).scalars()
        }
        version = await maps.latest(session, env.id)
        components: list[dict[str, Any]] = list(version.body["components"]) if version else []
        observed: list[Observation] = []
        states: dict[str, CheckState] = {}

        # The two log checks share one read of the new lines.
        cursor = checks[SECRETS_IN_LOGS].cursor if SECRETS_IN_LOGS in checks else None
        stmt = select(SignalLine).where(
            SignalLine.product == product, SignalLine.environment == env.key
        )
        if cursor:
            stmt = stmt.where(SignalLine.id > cursor)
        lines: Sequence[SignalLine] = list(
            (await session.execute(stmt.order_by(SignalLine.id).limit(self._limit))).scalars()
        )
        has_logs = any(
            TYPES.get(str(c["type"])) and TYPES[str(c["type"])].need == "log" for c in components
        )
        new_cursor = lines[-1].id if lines else cursor
        if not lines and not has_logs and cursor is None:
            for detection in (SECRETS_IN_LOGS, SIGN_IN_FAILURES):
                states[detection] = CheckState("no_source", "No log source on the map yet")
        else:
            read = f"{len(lines)} new line{'' if len(lines) == 1 else 's'} read"
            more = " (more waiting)" if len(lines) == self._limit else ""
            observed += secrets_in_logs(lines)
            observed += sign_in_failures(lines, self._threshold)
            states[SECRETS_IN_LOGS] = CheckState("running", read + more, new_cursor)
            states[SIGN_IN_FAILURES] = CheckState(
                "running",
                f"{read}{more}; {self._threshold} failures from one component open a finding",
                new_cursor,
            )

        states[DATABASE_CAN_WRITE], found = await self._databases(session, env, components)
        observed += found

        if version is None:
            states[RISKY_SETTINGS] = CheckState("no_source", "The map isn't saved yet")
        else:
            risky = risky_settings(components)
            observed += risky
            states[RISKY_SETTINGS] = CheckState(
                "running", f"Map v{version.number}: {len(components)} boxes checked"
            )
        return EnvironmentSweep(observed, states)

    async def _databases(
        self, session: AsyncSession, env: Environment, components: Sequence[dict[str, Any]]
    ) -> tuple[CheckState, list[Observation]]:
        boxes = [c for c in components if c["type"] == "database"]
        if not boxes:
            return CheckState("no_source", "No database box on the map"), []
        probes = {
            p.component_id: p
            for p in (
                await session.execute(
                    select(ComponentProbe).where(ComponentProbe.environment_id == env.id)
                )
            ).scalars()
        }
        observed: list[Observation] = []
        unchecked: list[str] = []
        failed: list[str] = []
        for box in boxes:
            values = box.get("values") or {}
            name, probe = str(box["name"]), probes.get(str(box["id"]))
            if probe is None or probe.writes_checked_at is None:
                unchecked.append(f"{name}: not checked yet")
            elif probe.writes_error:
                failed.append(f"{name}: {probe.writes_error}")
            elif probe.writes is None:
                unchecked.append(
                    f"{name}: {values.get('engine')} has no read-only check, or the box has no user"
                )
            elif probe.writes:
                observed.append(
                    database_can_write(
                        name, str(values.get("engine")), str(values.get("username")), probe.writes
                    )
                )
        checked = len(boxes) - len(unchecked) - len(failed)
        detail = "; ".join([f"{checked} of {len(boxes)} checked", *failed, *unchecked])[:500]
        state = "failed" if failed else "not_checked" if unchecked else "running"
        return CheckState(state, detail), observed


async def record(
    session: AsyncSession,
    product: str,
    environment: str,
    found: EnvironmentSweep,
    now: datetime,
) -> int:
    """Open a finding for each new observation, update the open ones, keep each check's state.
    The number of findings opened."""
    opened = 0
    for obs in found.observations:
        subject = obs.subject[:128]
        finding = await session.scalar(
            select(SecurityFinding).where(
                SecurityFinding.product == product,
                SecurityFinding.environment == environment,
                SecurityFinding.detection == obs.detection,
                SecurityFinding.subject == subject,
                SecurityFinding.status == "open",
            )
        )
        if finding is not None:
            if SEVERITY_RANK[obs.severity] > SEVERITY_RANK[finding.severity]:
                finding.severity = obs.severity
            finding.title, finding.verdict, finding.facts = obs.title[:200], obs.verdict, obs.facts
            finding.occurrences += obs.occurrences
            finding.last_seen = finding.updated_at = now
            continue
        finding = SecurityFinding(
            id=uuid.uuid4(),
            product=product,
            environment=environment,
            detection=obs.detection,
            subject=subject,
            severity=obs.severity,
            title=obs.title[:200],
            verdict=obs.verdict,
            facts=obs.facts,
            status="open",
            escalated=False,
            occurrences=obs.occurrences,
            first_seen=now,
            last_seen=now,
            created_at=now,
            updated_at=now,
        )
        session.add(finding)
        await session.flush()
        session.add(
            SecurityFindingEvent(
                finding_id=finding.id,
                seq=1,
                kind="opened",
                actor=ACTOR,
                text=obs.title[:1000],
                at=now,
            )
        )
        await AuditRepository(session).append_block(
            "SECURITY_FINDING_OPENED",
            {
                "detection": obs.detection,
                "subject": subject,
                "severity": obs.severity,
                "environment": environment,
            },
            actor=AuditActor.system(ACTOR),
            target_type="security_finding",
            target_id=str(finding.id),
            reason=obs.title[:500],
        )
        opened += 1
    for detection, state in found.checks.items():
        row = await session.scalar(
            select(SecurityCheck).where(
                SecurityCheck.product == product,
                SecurityCheck.environment == environment,
                SecurityCheck.detection == detection,
            )
        )
        if row is None:
            row = SecurityCheck(product=product, environment=environment, detection=detection)
            session.add(row)
        row.state, row.detail, row.checked_at = state.state, state.detail[:500], now
        if state.cursor is not None:
            row.cursor = state.cursor
    return opened
