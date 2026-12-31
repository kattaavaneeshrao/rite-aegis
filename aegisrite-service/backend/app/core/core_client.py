"""The connection to Core (Temporal), shared by the API and the worker."""

import asyncio

from temporalio.client import Client
from temporalio.contrib.opentelemetry import TracingInterceptor

from app.core.config import settings

# Task queue for platform jobs that belong to no product, such as agent heartbeats.
SYSTEM_TASK_QUEUE = "aegis.system"

_client: Client | None = None
_lock = asyncio.Lock()


def incidents_task_queue(product_key: str) -> str:
    """Each product's incidents run on their own queue, so one product can't block another
    (NFR-21, TRD 7.2)."""
    return f"{product_key.lower()}.incidents"


async def get_core_client() -> Client:
    """Connect on first use and reuse the connection afterwards."""
    global _client
    if _client is None:
        async with _lock:
            if _client is None:
                _client = await Client.connect(
                    settings.core_host,
                    namespace=settings.core_namespace,
                    interceptors=[TracingInterceptor()],
                )
    return _client
