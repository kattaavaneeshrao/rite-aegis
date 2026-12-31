import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

from app.core.config import settings
from app.core.logging import get_correlation_id
from app.schemas.incident import DetectionEventIn

logger = logging.getLogger(__name__)


class PoisonMessageError(Exception):
    """A message that can never be processed; the consumer logs it and moves past it."""


def _serialize(value: dict[str, Any]) -> bytes:
    return json.dumps(value).encode("utf-8")


class EventPublisher:
    """Publishes detection and lifecycle events to Kafka."""

    def __init__(self, bootstrap_servers: str = settings.kafka_bootstrap_servers) -> None:
        self.bootstrap_servers = bootstrap_servers
        self._producer: AIOKafkaProducer | None = None

    async def start(self) -> None:
        """Start the async Kafka producer; on failure, release it and leave the publisher idle."""
        producer = AIOKafkaProducer(
            bootstrap_servers=self.bootstrap_servers,
            value_serializer=_serialize,
        )
        try:
            await producer.start()
        except Exception as e:
            with contextlib.suppress(Exception):
                await producer.stop()
            logger.warning(
                "Could not connect to the Kafka broker at %s: %s",
                self.bootstrap_servers,
                str(e),
            )
            return
        self._producer = producer
        logger.info("Kafka EventPublisher connected to %s", self.bootstrap_servers)

    async def stop(self) -> None:
        """Gracefully shut down the producer."""
        if self._producer:
            await self._producer.stop()
            self._producer = None

    async def publish_detection(self, event: DetectionEventIn) -> bool:
        """Publish a detection event to the configured topic."""
        if not self._producer:
            await self.start()

        if not self._producer:
            logger.warning(
                "EventPublisher unavailable; detection event %s not sent", event.event_id
            )
            return False

        payload: dict[str, Any] = {
            "event": event.model_dump(mode="json"),
            "correlation_id": get_correlation_id(),
        }

        try:
            await self._producer.send_and_wait(
                topic=settings.detections_topic,
                value=payload,
                key=event.event_id.encode("utf-8"),
            )
            logger.info(
                "Published detection event %s to topic %s",
                event.event_id,
                settings.detections_topic,
            )
            return True
        except Exception as e:
            logger.error("Failed to publish detection event %s: %s", event.event_id, str(e))
            return False


class EventConsumer:
    """Background consumer with at-least-once delivery and exponential reconnect backoff.

    Offsets are committed only after a message is handled. If handling fails for any
    reason other than PoisonMessageError, the consumer reconnects and the message is
    delivered again, so handlers must be idempotent.
    """

    def __init__(
        self,
        bootstrap_servers: str = settings.kafka_bootstrap_servers,
        topic: str = settings.detections_topic,
        group_id: str = settings.consumer_group_id,
    ) -> None:
        self.bootstrap_servers = bootstrap_servers
        self.topic = topic
        self.group_id = group_id
        self._running = False
        self._task: asyncio.Task[None] | None = None

    async def start(self, message_handler: Callable[[bytes | None], Awaitable[None]]) -> None:
        """Launch background consumer task with resilient retry loop."""
        self._running = True
        self._task = asyncio.create_task(self._consume_loop(message_handler))

    async def stop(self) -> None:
        """Cancel background consumer task."""
        self._running = False
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _consume_loop(
        self, message_handler: Callable[[bytes | None], Awaitable[None]]
    ) -> None:
        retry_delay = 2.0
        max_retry_delay = 30.0

        while self._running:
            consumer: AIOKafkaConsumer | None = None
            try:
                consumer = AIOKafkaConsumer(
                    self.topic,
                    bootstrap_servers=self.bootstrap_servers,
                    group_id=self.group_id,
                    auto_offset_reset="earliest",
                    enable_auto_commit=False,
                )
                await consumer.start()
                logger.info(
                    "Connected EventConsumer to Kafka on %s (topic: %s)",
                    self.bootstrap_servers,
                    self.topic,
                )
                retry_delay = 2.0  # Reset backoff on successful connection

                async for msg in consumer:
                    if not self._running:
                        break
                    try:
                        await message_handler(msg.value)
                    except PoisonMessageError as poison:
                        logger.error(
                            "Skipping unprocessable message %s[%d]@%d: %s",
                            msg.topic,
                            msg.partition,
                            msg.offset,
                            str(poison),
                        )
                    await consumer.commit()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(
                    "EventConsumer error (%s). Reconnecting in %.1fs; uncommitted messages "
                    "will be delivered again",
                    str(e),
                    retry_delay,
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 1.5, max_retry_delay)
            finally:
                if consumer:
                    with contextlib.suppress(Exception):
                        await consumer.stop()
