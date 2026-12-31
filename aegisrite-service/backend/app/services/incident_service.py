"""Accepts detection events and hands each to its incident workflow (implementation guide 7.1).

The API and the detections consumer share this service. It checks the event against the
registry and the rule catalog, redacts the diagnostic pack, and then signals-with-start the
incident workflow for the event's grouping key. The workflow, not this service, records the
incident.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from app.core.config import settings
from app.core.core_client import get_core_client, incidents_task_queue
from app.core.errors import HTTP_422, AppError
from app.core.metrics import DETECTIONS_RECEIVED
from app.core.redaction import redact_sensitive_data
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.product_repo import ProductRepository
from app.schemas.audit import AuditActor
from app.schemas.incident import DetectionAccepted, DetectionEventIn
from app.workflows import lifecycle
from app.workflows.incident import IncidentWorkflow
from app.workflows.types import Detection, IncidentWorkflowInput


class IncidentStarter(Protocol):
    async def __call__(self, workflow_id: str, task_queue: str, detection: Detection) -> None: ...


async def start_incident_workflow(workflow_id: str, task_queue: str, detection: Detection) -> None:
    """Start the incident's workflow, or signal it if the incident is already open."""
    client = await get_core_client()
    await client.start_workflow(
        IncidentWorkflow.run,
        IncidentWorkflowInput(),
        id=workflow_id,
        task_queue=task_queue,
        id_reuse_policy=WorkflowIDReusePolicy.ALLOW_DUPLICATE,
        id_conflict_policy=WorkflowIDConflictPolicy.USE_EXISTING,
        start_signal="detection",
        start_signal_args=[detection],
    )


@dataclass(frozen=True)
class _Validated:
    product: str
    environment: str
    rule: str


def is_suspected(event: DetectionEventIn) -> bool:
    """Suspected when the decider said so, or was less sure than SUSPECTED_CONFIDENCE_BELOW
    (story 11, G10). A rule match decided without a confidence never is."""
    low = event.confidence is not None and event.confidence < settings.suspected_confidence_below
    return event.suspected or low


class IncidentService:
    def __init__(self, session: AsyncSession, starter: IncidentStarter | None = None) -> None:
        self.session = session
        self.starter = starter or start_incident_workflow

    async def accept_detection(
        self, event: DetectionEventIn, actor: AuditActor
    ) -> DetectionAccepted:
        """Validate the event and pass it to its incident workflow.

        Raises AppError: 422 for an unknown environment or rule; 503 when Core can't be
        reached, so callers retry (TRD 18.4).
        """
        keys = await self._validate(event)
        pack = redact_sensitive_data(event.diagnostic_pack)
        if event.evidence:
            # Shown on the incident's Evidence panel with time, level and request id (8.4).
            pack["evidence"] = redact_sensitive_data(
                [line.model_dump(mode="json", exclude_none=True) for line in event.evidence]
            )
        detection = Detection(
            event_id=event.event_id,
            product=keys.product,
            environment=keys.environment,
            rule=keys.rule,
            entity=event.entity,
            summary=event.summary,
            diagnostic_pack=pack,
            occurred_at=(event.occurred_at or datetime.now(UTC)).astimezone(UTC).isoformat(),
            actor=actor.name,
            actor_type=actor.type,
            classification=event.classification,
            confidence=event.confidence,
            reasoning=redact_sensitive_data(event.reasoning) if event.reasoning else None,
            decided_by=event.decided_by,
            priority=event.priority,
            candidate_ids=list(event.candidate_ids),
            suspected=is_suspected(event),
            storm=event.storm,
        )
        workflow_id = lifecycle.incident_workflow_id(
            keys.product, keys.environment, keys.rule, event.entity
        )
        try:
            await self.starter(workflow_id, incidents_task_queue(keys.product), detection)
        except Exception as exc:
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code="CORE_UNAVAILABLE",
                message="The incident workflow could not be started; try again shortly",
            ) from exc
        return DetectionAccepted(
            event_id=event.event_id,
            workflow_id=workflow_id,
            grouping_key=lifecycle.grouping_key(
                keys.product, keys.environment, keys.rule, event.entity
            ),
        )

    async def _validate(self, event: DetectionEventIn) -> _Validated:
        product = event.product.strip().upper()
        environment_key = event.environment.strip().upper()
        rule_code = event.rule_id.strip().upper()

        def rejected(code: str, message: str) -> AppError:
            DETECTIONS_RECEIVED.labels(product, environment_key, rule_code, "rejected").inc()
            return AppError(status_code=HTTP_422, code=code, message=message)

        environment = await ProductRepository(self.session).get_environment(
            product, environment_key
        )
        if environment is None:
            raise rejected(
                "UNKNOWN_ENVIRONMENT", f"{product}/{environment_key} is not in the product registry"
            )
        rule = await CatalogRepository(self.session).get_rule(environment.product_id, rule_code)
        if rule is None or not rule.enabled:
            raise rejected("UNKNOWN_RULE", f"Rule {rule_code} is not an enabled {product} rule")
        return _Validated(product=product, environment=environment_key, rule=rule_code)
