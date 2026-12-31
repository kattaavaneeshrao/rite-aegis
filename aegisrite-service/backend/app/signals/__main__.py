"""Run the signals service:  python -m app.signals

Exits non-zero, naming the problem, if the integrations key (INTEGRATION_KEYS_FILE) can't be
read: without it no System Map's Loki secrets can be opened. A product whose signal mapping is
missing or invalid doesn't stop the service; its sources are reported failed, with the reason.
"""

import asyncio
import contextlib
import signal
import sys

from prometheus_client import start_http_server

from app.core.config import settings
from app.core.logging import setup_logging
from app.core.telemetry import setup_tracing
from app.integrations.secrets import SecretsUnavailableError
from app.signals import service


async def _main() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signal_number in (signal.SIGTERM, signal.SIGINT):
        # Not available on Windows' event loop; Ctrl+C still stops it there.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(signal_number, stop.set)
    await service.run(stop)


def main() -> None:
    setup_logging()
    setup_tracing("signals")
    start_http_server(settings.signals_metrics_port)
    try:
        asyncio.run(_main())
    except SecretsUnavailableError as exc:
        sys.exit(f"Signals service not started: {exc}")


if __name__ == "__main__":
    main()
