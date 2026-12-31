"""Task: delete the sandbox workspace of a work item that has ended."""

from __future__ import annotations

import asyncio
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.celery_app import celery_app
from aegis_sdlc.core.config import Settings
from aegis_sdlc.sandbox.client import HttpSandboxClient
from aegis_sdlc.security.keys import Signer
from aegis_sdlc.tasks.runtime import run_task
from aegis_sdlc.workspace import lifecycle


@celery_app.task(name="workspace.release")
def release_workspace_task(work_item_id: str) -> bool:
    """Delete the workspace in sandboxd and mark it released. Returns False if no live row was marked.

    A failure is not retried here: the tick sends the task again for workspaces still live ten minutes later.
    """

    async def work(factory: async_sessionmaker[AsyncSession], settings: Settings, signer: Signer) -> bool:
        sandbox = HttpSandboxClient.from_settings(settings)
        try:
            return await lifecycle.release_workspace(factory, sandbox, uuid.UUID(work_item_id))
        finally:
            await sandbox.aclose()

    return asyncio.run(run_task(work))
