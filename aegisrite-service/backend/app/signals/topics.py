"""Each product's Kafka topics, made by the signals service when it first handles the product
(story M-04; detection plan section 5). Products are registered while Aegis runs, so their topics
can't be listed in .env for kafka-init any more.

    <SIGNALS_RAW_TOPIC_PREFIX>.<product>     redacted lines from the product's connectors
    <SIGNALS_NORM_TOPIC_PREFIX>.<product>    mapped and validated signals
    <SIGNALS_DLQ_TOPIC_PREFIX>.<product>     signals ingest refused, with the reason
    <CANDIDATES_TOPIC_PREFIX>.<product>      candidates for the Detection workflow

Existing topics are left as they are.
"""

import logging
from collections.abc import Iterable

from aiokafka.admin import AIOKafkaAdminClient, NewTopic

from app.core.config import settings
from app.schemas.signals import topic

logger = logging.getLogger(__name__)
HOUR_MS = 3600 * 1000


def product_topics(product: str) -> dict[str, int]:
    """Topic name -> retention in hours, as kafka-init made them before."""
    raw, norm = settings.signals_raw_retention_hours, settings.signals_norm_retention_hours
    return {
        topic(settings.signals_raw_topic_prefix, product): raw,
        topic(settings.signals_norm_topic_prefix, product): norm,
        topic(settings.signals_dlq_topic_prefix, product): raw,
        topic(settings.candidates_topic_prefix, product): norm,
    }


async def ensure_topics(products: Iterable[str]) -> list[str]:
    """Make whichever of the products' topics don't exist yet; returns those it made. Raises if
    one is still missing afterwards, so the caller tries again."""
    wanted: dict[str, int] = {}
    for product in products:
        wanted |= product_topics(product)
    if not wanted:
        return []
    admin = AIOKafkaAdminClient(bootstrap_servers=settings.kafka_bootstrap_servers)
    await admin.start()
    try:
        existing = set(await admin.list_topics())
        missing = [name for name in wanted if name not in existing]
        if missing:
            await admin.create_topics(
                [
                    NewTopic(
                        name,
                        num_partitions=settings.kafka_topic_partitions,
                        replication_factor=settings.kafka_topic_replication,
                        topic_configs={"retention.ms": str(wanted[name] * HOUR_MS)},
                    )
                    for name in missing
                ]
            )
            still = sorted(set(missing) - set(await admin.list_topics()))
            if still:
                raise RuntimeError(f"Kafka didn't create {', '.join(still)}")
            logger.info("Made Kafka topics %s", ", ".join(missing))
        return missing
    finally:
        await admin.close()
