import json
import logging
from typing import Any

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.database import async_session_factory
from app.core.errors import AppError
from app.core.logging import correlation_id_ctx
from app.schemas.audit import AuditActor
from app.schemas.incident import DetectionEventIn
from app.services.event_bus import PoisonMessageError
from app.services.incident_service import IncidentService, IncidentStarter

logger = logging.getLogger(__name__)

# The service identity the consumer acts under; it appears as the actor in the ledger.
CONSUMER_ACTOR = AuditActor.system("detections-consumer")


async def handle_detection_message(
    raw: bytes | None,
    session_factory: async_sessionmaker[AsyncSession] = async_session_factory,
    starter: IncidentStarter | None = None,
) -> None:
    """Hand one message from the detections topic to its incident workflow.

    Malformed messages and events the registry rejects raise PoisonMessageError so the
    consumer skips them. Any other failure, including Core being unreachable, propagates and
    the message is delivered again (TRD 18.4); that is safe because the incident workflow
    ignores an event id it has already recorded.
    """
    try:
        envelope: Any = json.loads(raw) if raw is not None else None
        event = DetectionEventIn.model_validate(envelope["event"])
    except (ValueError, TypeError, KeyError) as exc:
        # json.JSONDecodeError and pydantic's ValidationError are both ValueErrors.
        reason = exc.errors() if isinstance(exc, ValidationError) else str(exc)
        raise PoisonMessageError(f"Malformed detection message: {reason}") from exc

    correlation_id = envelope.get("correlation_id") if isinstance(envelope, dict) else None
    token = correlation_id_ctx.set(str(correlation_id or f"event:{event.event_id}"))
    try:
        async with session_factory() as session:
            try:
                accepted = await IncidentService(session, starter).accept_detection(
                    event, CONSUMER_ACTOR
                )
            except AppError as exc:
                if exc.status_code < 500:
                    raise PoisonMessageError(f"{exc.code}: {exc.message}") from exc
                raise
        logger.info("Detection event %s handed to %s", event.event_id, accepted.workflow_id)
    finally:
        correlation_id_ctx.reset(token)
