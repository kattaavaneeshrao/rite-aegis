import json

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.detection_handler import CONSUMER_ACTOR, handle_detection_message
from app.services.event_bus import PoisonMessageError
from tests.events import generate_f01_event
from tests.fakes import RecordingStarter


@pytest.mark.parametrize(
    "raw",
    [None, b"not json", b"[]", b'"text"', b'{"no_event": 1}', b'{"event": {}}'],
)
async def test_malformed_messages_are_skipped_as_poison(raw: bytes | None) -> None:
    with pytest.raises(PoisonMessageError):
        await handle_detection_message(raw, starter=RecordingStarter())


async def test_message_is_handed_to_the_workflow_as_the_consumer(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    starter = RecordingStarter()
    event = generate_f01_event()
    raw = json.dumps({"event": event.model_dump(mode="json"), "correlation_id": "c-1"}).encode()

    await handle_detection_message(raw, session_factory, starter)

    [(workflow_id, _, detection)] = starter.calls
    assert workflow_id == "incident:RITESYNC:LOCAL_STACK:F01:STG_O2C_ORDERS"
    assert detection.actor == CONSUMER_ACTOR.name
    assert detection.actor_type == "system"


@pytest.mark.parametrize(
    "change",
    [
        {"environment": "NOWHERE"},
        {"rule_id": "F99"},
    ],
)
async def test_rejected_event_message_is_poison(
    session_factory: async_sessionmaker[AsyncSession],
    seeded_catalog: None,
    change: dict[str, object],
) -> None:
    starter = RecordingStarter()
    event = generate_f01_event().model_copy(update=change)
    raw = json.dumps({"event": event.model_dump(mode="json")}).encode()

    with pytest.raises(PoisonMessageError):
        await handle_detection_message(raw, session_factory, starter)
    assert starter.calls == []


async def test_core_down_is_retried_not_skipped(
    session_factory: async_sessionmaker[AsyncSession], seeded_catalog: None
) -> None:
    raw = json.dumps({"event": generate_f01_event().model_dump(mode="json")}).encode()

    # Not PoisonMessageError: the consumer leaves the offset uncommitted and retries.
    with pytest.raises(Exception, match="could not be started") as info:
        await handle_detection_message(raw, session_factory, RecordingStarter(fail=True))
    assert not isinstance(info.value, PoisonMessageError)
