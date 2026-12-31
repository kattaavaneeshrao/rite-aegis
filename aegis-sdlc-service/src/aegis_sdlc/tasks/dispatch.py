"""Enqueueing background work, behind an interface the API and tests can swap."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from typing import Protocol

from kombu.exceptions import OperationalError

logger = logging.getLogger(__name__)


class TaskDispatcher(Protocol):
    """Enqueues tasks. Always called after the transaction that made them necessary has committed."""

    def enqueue_intake_check(self, work_item_id: uuid.UUID) -> None:
        """Run the intake checks for a work item."""
        ...

    def enqueue_event_delivery(self, event_id: str) -> None:
        """Deliver one outbox event."""
        ...

    def enqueue_admit(self) -> None:
        """Admit queued work items into the slots that are free."""
        ...

    def enqueue_stage_run(self, stage_run_id: uuid.UUID) -> None:
        """Execute one stage run."""
        ...

    def enqueue_signal(self, work_item_id: uuid.UUID, signal_json: str) -> None:
        """Apply an outside signal (see `orchestrator.outcomes.Signal`) to a work item."""
        ...

    def enqueue_workspace_release(self, work_item_id: uuid.UUID) -> None:
        """Delete the sandbox workspace of a work item that has ended."""
        ...

    def enqueue_graph_resume(self, work_item_id: uuid.UUID, delay_seconds: int = 0) -> None:
        """Wake a work item's graph (a signal arrived, or its decider's model may answer again), after a delay."""
        ...

    def enqueue_github_event(self, delivery_id: str, event: str, payload_json: str) -> None:
        """Handle one verified GitHub webhook delivery (see `git.sync`)."""
        ...

    def enqueue_host_event(self, provider: str, delivery_id: str, event: str, payload_json: str) -> None:
        """Handle one verified GitLab, Bitbucket or Azure DevOps webhook delivery (see `git.host_webhooks`)."""
        ...


class CeleryDispatcher:
    """Sends the tasks to the Celery broker.

    A broker outage is logged, not raised: the data is already committed, and the outbox sweep
    re-drives undelivered events. (Work left `RECEIVED`, queued or dispatched is picked up by the scheduled tick.)
    """

    def enqueue_intake_check(self, work_item_id: uuid.UUID) -> None:
        """Send `intake.check`."""
        from aegis_sdlc.tasks.intake import check_work_item

        self._send(check_work_item.delay, str(work_item_id))

    def enqueue_event_delivery(self, event_id: str) -> None:
        """Send `events.deliver`."""
        from aegis_sdlc.tasks.events import deliver_event

        self._send(deliver_event.delay, event_id)

    def enqueue_admit(self) -> None:
        """Send `orchestrator.admit`."""
        from aegis_sdlc.tasks.orchestrator import admit_task

        self._send(admit_task.delay)

    def enqueue_stage_run(self, stage_run_id: uuid.UUID) -> None:
        """Send `stages.run`."""
        from aegis_sdlc.tasks.orchestrator import run_stage_task

        self._send(run_stage_task.delay, str(stage_run_id))

    def enqueue_signal(self, work_item_id: uuid.UUID, signal_json: str) -> None:
        """Send `orchestrator.signal`."""
        from aegis_sdlc.tasks.orchestrator import signal_task

        self._send(signal_task.delay, str(work_item_id), signal_json)

    def enqueue_workspace_release(self, work_item_id: uuid.UUID) -> None:
        """Send `workspace.release`."""
        from aegis_sdlc.tasks.workspace import release_workspace_task

        self._send(release_workspace_task.delay, str(work_item_id))

    def enqueue_graph_resume(self, work_item_id: uuid.UUID, delay_seconds: int = 0) -> None:
        """Send `graph.resume` (after `delay_seconds`)."""
        from aegis_sdlc.tasks.orchestrator import resume_graph_task

        try:
            resume_graph_task.apply_async(args=(str(work_item_id),), countdown=max(delay_seconds, 0))
        except OperationalError:
            logger.error("could not enqueue task", extra={"context": {"arguments": [str(work_item_id)]}})

    def enqueue_github_event(self, delivery_id: str, event: str, payload_json: str) -> None:
        """Send `github.event`."""
        from aegis_sdlc.tasks.github import github_event

        self._send(github_event.delay, delivery_id, event, payload_json)

    def enqueue_host_event(self, provider: str, delivery_id: str, event: str, payload_json: str) -> None:
        """Send `github.host_event`."""
        from aegis_sdlc.tasks.github import host_event

        self._send(host_event.delay, provider, delivery_id, event, payload_json)

    @staticmethod
    def _send(delay: Callable[..., object], *arguments: str) -> None:
        try:
            delay(*arguments)
        except OperationalError:
            logger.error("could not enqueue task", extra={"context": {"arguments": list(arguments)}})
