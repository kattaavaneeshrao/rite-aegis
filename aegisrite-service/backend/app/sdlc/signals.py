"""Telling an incident's workflow how its code fix ended (the `code_fix_outcome` signal)."""

import logging
from collections.abc import Awaitable, Callable

from temporalio.service import RPCError, RPCStatusCode

from app.core.core_client import get_core_client
from app.sdlc.types import CodeFixOutcome

logger = logging.getLogger(__name__)

SIGNAL = "code_fix_outcome"
# True: the workflow has it. False: there is no workflow to tell (the incident has closed).
# Raises when Core cannot be reached, so the delivery is not acknowledged and is sent again.
Signaller = Callable[[str, CodeFixOutcome], Awaitable[bool]]


async def signal_outcome(workflow_id: str, outcome: CodeFixOutcome) -> bool:
    """Send the outcome to the incident's workflow."""
    client = await get_core_client()
    try:
        await client.get_workflow_handle(workflow_id).signal(SIGNAL, outcome)
    except RPCError as exc:
        if exc.status == RPCStatusCode.NOT_FOUND:
            logger.warning("SDLC: no workflow %s to tell that the code fix ended", workflow_id)
            return False
        raise
    return True
