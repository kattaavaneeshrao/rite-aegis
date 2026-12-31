"""Deliver outbox events to the client's webhook, with retries, one work item in order.

An event that keeps failing is retried with a growing pause (up to an hour). Once the oldest undelivered event of a
work item has failed for `PARK_AFTER` or `PARK_AFTER_ATTEMPTS` attempts, every undelivered event of that work item is
parked: the sweep stops trying, an error is logged, `/metrics` counts them, and an operator replays them when the
client can take them again (`aegis-sdlc events parked`, `aegis-sdlc events replay <work item id>`). Other work items'
events are not held up meanwhile.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from enum import StrEnum

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.models.tables import WorkItemEvent
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.repositories import events as events_repo
from aegis_sdlc.security.jws import make_token
from aegis_sdlc.security.keys import Signer
from aegis_sdlc.services.step_log import canonical_json

logger = logging.getLogger(__name__)

SWEEP_BATCH = 100
# when delivery gives up on a work item's events (an operator replays them)
PARK_AFTER = timedelta(hours=72)
PARK_AFTER_ATTEMPTS = 50
_BASE_DELAY_SECONDS = 30
_MAX_DELAY_SECONDS = 3600
_TIMEOUT_SECONDS = 10.0


class DeliveryResult(StrEnum):
    DELIVERED = "delivered"
    FAILED = "failed"
    # an earlier event of the same work item is still undelivered
    WAITING = "waiting"
    # already delivered, not due yet, parked, being delivered elsewhere, or unknown
    SKIPPED = "skipped"
    # failed again, and the work item's events are now parked
    PARKED = "parked"


def backoff_seconds(attempts: int) -> int:
    """Delay before the next attempt: 30 s doubling per failed attempt, capped at one hour."""
    return min(_BASE_DELAY_SECONDS * (1 << min(attempts, 12)), _MAX_DELAY_SECONDS)


async def deliver(
    factory: async_sessionmaker[AsyncSession],
    *,
    signer: Signer,
    settings: Settings,
    event_id: str,
    now: datetime | None = None,
) -> DeliveryResult:
    """Try once to POST an event to its client's webhook.

    The event row is locked (skipping rows another worker holds) for the duration of the call, so
    one event is never sent twice at the same moment. The receiver dedupes on the token `jti`,
    which is the `event_id`, for the rare retry after a lost answer.

    Args:
        factory: Session factory.
        signer: Key that signs the delivery token.
        settings: Provides `service_id`.
        event_id: Event to deliver.
        now: Current time; defaults to the system clock. Tests move it forward to pass the backoff.

    Returns:
        What happened. Failures are recorded on the row and retried by `sweep`, never raised.
    """
    moment = now or datetime.now(UTC)
    async with factory() as session, session.begin():
        event = await events_repo.lock_for_delivery(session, event_id)
        if (
            event is None
            or event.delivered_at is not None
            or event.parked_at is not None
            or event.next_attempt_at > moment
        ):
            return DeliveryResult.SKIPPED
        if await events_repo.has_earlier_undelivered(session, event):
            return DeliveryResult.WAITING
        client = await clients_repo.get(session, event.client_id)
        if client is None:
            return await _failed(session, event, "client no longer exists", moment)

        body = canonical_json(event.payload).encode()
        token, _ = make_token(
            signer,
            iss=settings.service_id,
            aud=client.id,
            body=body,
            jti=event.event_id,
            now=moment.timestamp(),
        )
        error = await _post(client.webhook_url, body, token)
        if error is None:
            event.delivered_at = moment
            event.last_error = None
            return DeliveryResult.DELIVERED
        return await _failed(session, event, error, moment)


async def _failed(
    session: AsyncSession, event: WorkItemEvent, error: str, moment: datetime
) -> DeliveryResult:
    """Record a failed attempt; park the work item's events when delivery has failed long enough."""
    event.attempts += 1
    event.last_error = error
    event.next_attempt_at = moment + timedelta(seconds=backoff_seconds(event.attempts))
    if event.attempts < PARK_AFTER_ATTEMPTS and moment - event.occurred_at < PARK_AFTER:
        return DeliveryResult.FAILED
    await session.flush()
    parked = await events_repo.park_item(session, event.work_item_id, moment)
    logger.error(
        "events of a work item parked: delivery keeps failing",
        extra={
            "context": {
                "work_item_id": str(event.work_item_id),
                "client_id": event.client_id,
                "event_id": event.event_id,
                "attempts": event.attempts,
                "last_error": error,
                "events_parked": parked,
            }
        },
    )
    return DeliveryResult.PARKED


async def _post(url: str, body: bytes, token: str) -> str | None:
    """POST the body; return None on 2xx, else a short error that never includes the response body."""
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS, follow_redirects=False) as http:
            response = await http.post(
                url,
                content=body,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
    except httpx.HTTPError as exc:
        return type(exc).__name__
    if response.is_success:
        return None
    return f"HTTP {response.status_code}"


async def next_in_line(
    factory: async_sessionmaker[AsyncSession], event_id: str, *, now: datetime | None = None
) -> str | None:
    """The next due event of the same work item after `event_id` was delivered, to send at once.

    Events of one work item go out in order, so an event created while an earlier one was still pending finds it
    `WAITING` and is left to the sweep, which takes one event per work item every 30 s. Seen live: an agent run writes
    dozens of `step` events in a minute, and its `failed` event reached Aegis 25 minutes later. Handing on to the next
    event as soon as one is delivered keeps the order and drains the queue in seconds.
    """
    async with factory() as session:
        return await events_repo.next_due_of_same_item(session, event_id, now or datetime.now(UTC))


async def sweep(factory: async_sessionmaker[AsyncSession], *, now: datetime | None = None) -> list[str]:
    """Return ids of events due for delivery (at most `SWEEP_BATCH`); the caller enqueues them."""
    async with factory() as session:
        return await events_repo.due_event_ids(session, now or datetime.now(UTC), SWEEP_BATCH)
