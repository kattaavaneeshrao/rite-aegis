"""The Audit agent's hourly check (BR-AGT-01; built 19 Oct as the Oversight agent's, moved to the
Audit agent in Aegis v2 B1b): the audit ledger's hash chain.

Every hour, on `aegis.system`, it reads the whole ledger and verifies that each block follows
the one before and is untouched (app.services.audit_service.verify_chain_integrity), as the
Audit Ledger page's Verify does on demand. The ledger is Aegis's own, shared by every
application, so the result goes to every registered environment:

- the Security page's Coverage tab shows the check and what it found (`security_checks`);
- a broken chain opens a critical finding there (`audit_chain`), updated while it stays open;
- and a U01 incident, at CRITICAL, through the same intake as every detection, so the next
  hour's check joins the open incident rather than opening another.

It uses no model and changes nothing in the ledger (the periodic review of decisions, which will,
comes in B7). Pausing the Audit agent in an environment skips the check there and says so. Its
heartbeat comes with the other agents' (app.workflows.heartbeat), so its card says Running while
the worker runs.
"""

import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from temporalio import activity

from app.core.agent_keys import AUDIT
from app.core.errors import AppError
from app.detection.activities import agent_paused
from app.models.audit import AuditBlock
from app.models.product import Environment, Product
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor, AuditVerifyResponse
from app.schemas.incident import DetectionEventIn
from app.security.detections import AUDIT_CHAIN, Observation
from app.security.sweep import CheckState, EnvironmentSweep, record
from app.services.agent_runs import RunStep, activity_workflow_id, record_agent_run
from app.services.audit_service import verify_chain_integrity
from app.services.incident_service import IncidentService, IncidentStarter
from app.services.platform_rules import UNCLASSIFIED
from app.services.retention import latest_checkpoint

logger = logging.getLogger(__name__)

AUDIT_AGENT = AUDIT
AUDIT_ACTOR = AuditActor.system("aegis-audit")
LEDGER_ENTITY = "AUDIT_LEDGER"
# The product and environment of a run that belongs to no application (the ledger is shared).
ALL = "ALL"
PAUSED = EnvironmentSweep(
    [],
    {
        AUDIT_CHAIN: CheckState(
            "not_checked", "The Audit agent is paused here, so the chain was not checked"
        )
    },
)


def _observation(result: AuditVerifyResponse) -> Observation:
    facts = [f"{result.total_blocks} blocks read", result.verification_message]
    if result.corrupted_sequence is not None:
        facts.append(f"First bad block: #{result.corrupted_sequence}")
    return Observation(
        AUDIT_CHAIN,
        "audit ledger",
        "critical",
        "The audit ledger's hash chain is broken",
        "A block was changed, removed or added out of order, so the ledger can no longer prove "
        "what happened. Find out who could write to the database, and keep a copy of it as it is.",
        facts,
    )


def _event(
    result: AuditVerifyResponse, product: str, environment: str, now: datetime
) -> DetectionEventIn:
    # One event id per environment per hour: a retry is a no-op, the next hour joins the incident.
    return DetectionEventIn(
        event_id=f"audit-{product}-{environment}-{now:%Y%m%d%H}"[:64],
        rule_id=UNCLASSIFIED,
        product=product,
        environment=environment,
        entity=LEDGER_ENTITY,
        summary=f"The audit ledger's hash chain is broken: {result.verification_message}"[:255],
        diagnostic_pack={"audit": result.model_dump()},
        occurred_at=now,
        classification="new_anomaly",
        reasoning="The Audit agent's hourly check of the audit ledger found it broken.",
        priority="CRITICAL",
    )


class AuditActivities:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        starter: IncidentStarter | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.session_factory = session_factory
        self.starter = starter
        self._now = now

    @activity.defn(name="verify_audit_chain")
    async def verify_audit_chain(self) -> bool:
        """Verify the ledger and record the result in every environment; whether it is intact."""
        started_at, started = self._now(), time.monotonic()
        async with self.session_factory() as session:
            blocks: list[AuditBlock] = await AuditRepository(session).get_all_ordered()
            # Verified from where retention left it (app.services.retention).
            checkpoint = await latest_checkpoint(session)
            anchor = (checkpoint.sequence_number, checkpoint.block_hash) if checkpoint else None
            result = verify_chain_integrity(blocks, anchor=anchor)
            environments = list(
                (
                    await session.execute(
                        select(Product.key, Environment.key).join(
                            Environment, Environment.product_id == Product.id
                        )
                    )
                ).all()
            )
        now = self._now()
        state = CheckState(
            "running",
            (
                f"{result.total_blocks} blocks verified; the chain is intact"
                if result.valid
                else f"Broken: {result.verification_message}"
            )[:500],
        )
        found = EnvironmentSweep(
            [] if result.valid else [_observation(result)], {AUDIT_CHAIN: state}
        )
        verified_ms = int((time.monotonic() - started) * 1000)
        checked = 0
        for product, environment in environments:
            async with self.session_factory() as session:
                # The Audit agent's pause switch (Governance) stops the check in that environment.
                paused = await agent_paused(session, AUDIT_AGENT, product, environment)
                if paused:
                    await record(session, product, environment, PAUSED, now)
                else:
                    checked += 1
                    await record(session, product, environment, found, now)
                await session.commit()
            if not result.valid and not paused:
                await self._open_incident(result, product, environment, now)
        if checked or not environments:
            await self._record_run(result, started_at, verified_ms, checked)
        if not result.valid:
            logger.error("The audit ledger's hash chain is broken: %s", result.verification_message)
        return result.valid

    async def _record_run(
        self, result: AuditVerifyResponse, started_at: datetime, verified_ms: int, checked: int
    ) -> None:
        """The check in the Audit agent's run history (so the Agents page counts it). The ledger
        is Aegis's own, shared by every application, so the run belongs to none: ALL."""
        verdict = "intact" if result.valid else "broken"
        async with self.session_factory() as session:
            await record_agent_run(
                session,
                AUDIT_AGENT,
                capability="verify_audit_chain",
                product=ALL,
                environment=ALL,
                workflow_id=activity_workflow_id("audit-chain"),
                trigger="schedule",
                completed=True,
                outcome=verdict,
                started_at=started_at,
                ended_at=self._now(),
                steps=[
                    RunStep(
                        "verify_chain",
                        verified_ms,
                        output={
                            "valid": result.valid,
                            "blocks": result.total_blocks,
                            "corrupted_sequence": result.corrupted_sequence,
                            "environments_recorded": checked,
                        },
                        # The check has no model: its finding, in words, is the reasoning.
                        rationale=result.verification_message,
                    )
                ],
            )
            await session.commit()

    async def _open_incident(
        self, result: AuditVerifyResponse, product: str, environment: str, now: datetime
    ) -> None:
        async with self.session_factory() as session:
            try:
                await IncidentService(session, self.starter).accept_detection(
                    _event(result, product, environment, now), AUDIT_ACTOR
                )
            except AppError as exc:
                if exc.status_code >= status.HTTP_500_INTERNAL_SERVER_ERROR:
                    raise  # Core unreachable: the activity is retried
                logger.warning("No incident for %s/%s: %s", product, environment, exc.message)
