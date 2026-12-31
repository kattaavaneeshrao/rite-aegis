"""Builders and fakes shared by the integration tests."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass, field

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.clients.base import ApprovalCheck, ClientUnavailable
from aegis_sdlc.models.tables import WorkItem
from aegis_sdlc.security.jws import make_token
from aegis_sdlc.security.keys import Signer

CLIENT_ID = "aegis"
SERVICE_ID = "aegis-sdlc"
WEBHOOK_URL = "https://aegis.test/hooks/sdlc"


def valid_request(**overrides: JsonValue) -> dict[str, JsonValue]:
    """A request body that passes validation and every intake check for the seeded client."""
    body: dict[str, JsonValue] = {
        "incident_id": "INC-1",
        "diagnosis_id": "DIAG-1",
        "plan_id": "PLAN-1",
        "approval_id": "APPR-1",
        "approver": "alice@example.com",
        "requester": "bob@example.com",
        "repository": {"host": "github", "owner": "acme", "name": "shop"},
        "base_branch": "main",
        "acceptance_check": "the checkout total no longer drops the last item",
    }
    body.update(overrides)
    return body


def to_bytes(payload: dict[str, JsonValue]) -> bytes:
    """The exact bytes a client would send."""
    return json.dumps(payload, separators=(",", ":")).encode()


def auth_headers(
    signer: Signer,
    body: bytes,
    *,
    iss: str = CLIENT_ID,
    aud: str = SERVICE_ID,
    idempotency_key: str | None = None,
) -> dict[str, str]:
    """Headers for one signed request; every call gets a fresh `jti`."""
    token, _ = make_token(signer, iss=iss, aud=aud, body=body)
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


@dataclass
class RecordingDispatcher:
    """Stands in for Celery: remembers what would have been enqueued."""

    intake_checks: list[uuid.UUID] = field(default_factory=list)
    deliveries: list[str] = field(default_factory=list)
    admits: int = 0
    stage_runs: list[uuid.UUID] = field(default_factory=list)
    signals: list[tuple[uuid.UUID, str]] = field(default_factory=list)
    workspace_releases: list[uuid.UUID] = field(default_factory=list)
    github_events: list[tuple[str, str, str]] = field(default_factory=list)
    host_events: list[tuple[str, str, str, str]] = field(default_factory=list)
    graph_resumes: list[tuple[uuid.UUID, int]] = field(default_factory=list)

    def enqueue_intake_check(self, work_item_id: uuid.UUID) -> None:
        self.intake_checks.append(work_item_id)

    def enqueue_event_delivery(self, event_id: str) -> None:
        self.deliveries.append(event_id)

    def enqueue_admit(self) -> None:
        self.admits += 1

    def enqueue_stage_run(self, stage_run_id: uuid.UUID) -> None:
        self.stage_runs.append(stage_run_id)

    def enqueue_signal(self, work_item_id: uuid.UUID, signal_json: str) -> None:
        self.signals.append((work_item_id, signal_json))

    def enqueue_workspace_release(self, work_item_id: uuid.UUID) -> None:
        self.workspace_releases.append(work_item_id)

    def enqueue_graph_resume(self, work_item_id: uuid.UUID, delay_seconds: int = 0) -> None:
        self.graph_resumes.append((work_item_id, delay_seconds))

    def enqueue_github_event(self, delivery_id: str, event: str, payload_json: str) -> None:
        self.github_events.append((delivery_id, event, payload_json))

    def enqueue_host_event(self, provider: str, delivery_id: str, event: str, payload_json: str) -> None:
        self.host_events.append((provider, delivery_id, event, payload_json))


@dataclass
class FakeAdapter:
    """An approval check with a scripted answer."""

    recorded: bool = True
    detail: str = "approval recorded"
    unavailable: bool = False
    # a check blocks here until the test opens the gate; `entered` says one is waiting (no wall clock involved)
    gate: asyncio.Event | None = None
    entered: asyncio.Event = field(default_factory=asyncio.Event)
    calls: int = 0

    async def approval_recorded(self, item: WorkItem) -> ApprovalCheck:
        self.calls += 1
        self.entered.set()
        if self.gate is not None:
            await self.gate.wait()
        if self.unavailable:
            raise ClientUnavailable("Aegis unreachable: ConnectError")
        return ApprovalCheck(self.recorded, self.detail)
