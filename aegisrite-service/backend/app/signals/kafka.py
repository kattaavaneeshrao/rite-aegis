"""Kafka for the signals service: the connector's sink, and the producer it shares.

`KafkaSink` is the production sink the connector SDK leaves to "the Kafka work": it publishes a
connector's events to `signals.raw.<product>`, keyed by `environment:component` (TRD 8.1). It
lives here rather than in the SDK so the SDK stays free of a Kafka client.
"""

import asyncio
from collections.abc import Sequence

from aegis_connector.errors import SinkError
from aegis_connector.events import SignalEvent
from aiokafka import AIOKafkaProducer

from app.core.config import settings


def make_producer() -> AIOKafkaProducer:
    """Waits for every replica and never writes a message twice on a retry."""
    return AIOKafkaProducer(
        bootstrap_servers=settings.kafka_bootstrap_servers,
        acks="all",
        enable_idempotence=True,
        linger_ms=20,
    )


class KafkaSink:
    def __init__(self, producer: AIOKafkaProducer, topic: str) -> None:
        self._producer = producer
        self._topic = topic

    async def publish(self, events: Sequence[SignalEvent]) -> None:
        """All or nothing for the runner: if any send fails it raises SinkError, the cursor is not
        saved, and the batch is read again (repeats are dropped by ingest)."""
        try:
            sends = [
                await self._producer.send(
                    self._topic,
                    value=event.to_json().encode("utf-8"),
                    key=event.partition_key.encode("utf-8"),
                )
                for event in events
            ]
            await asyncio.gather(*sends)
        except Exception as error:
            raise SinkError(f"could not publish to {self._topic}: {error}") from error

    async def aclose(self) -> None:
        # The producer is shared by every instance; the service stops it once.
        return None
