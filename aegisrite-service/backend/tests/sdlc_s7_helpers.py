"""Builders and fixtures for the approval-check and events-receiver tests (stories S6 and S7): an
approved code fix as the approval leaves it (work item, timeline entry, ledger block), the events
the SDLC service sends (contracts/sdlc-service.v1.yaml), a recording stand-in for the signal to the
incident's workflow, and a client that posts events signed as the service.

Fixtures are imported by the test files (`# noqa: F401`), as the other helper modules do.
"""

import json
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import Response
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.sdlc import get_event_service
from app.main import app
from app.models.audit import AuditBlock
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.sdlc import SdlcEvent, SdlcWorkItem
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.sdlc.events import EventService
from app.sdlc.types import CodeFixOutcome, WatchRequest
from tests.incident_helpers import raise_incident
from tests.sdlc_helpers import SdlcClient

Factory = async_sessionmaker[AsyncSession]

APPROVER = "approver@aegis.test"
REQUESTER = "operator@aegis.test"
WORK_ITEM = "wi-0001"
MOMENT = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)

# What each event's `data` holds (the contract's schemas), for the events that need some.
EVENT_DATA: dict[str, dict[str, Any]] = {
    "accepted": {},
    "rejected": {"reason": "repository_not_allowed", "detail": "The repository is not registered"},
    "needs_info": {
        "question_id": "q-1",
        "question": "Which retry limit should the loader use?",
        "stage": "planner",
        "reminder": False,
    },
    "not_reproducible": {"reason": "The failure needs production data"},
    "environment_issue": {
        "summary": "The warehouse connection pool is exhausted",
        "suggested_fix": "Raise the pool size to 20",
        "evidence": "TimeoutError: QueuePool limit of size 5 reached",
    },
    "deployed": {"head_sha": "9f2c1ab", "evidence": "GET /version returned 9f2c1ab"},
    "post_qa_failed": {"round": 2, "details": "The failure still reproduces after the deploy"},
    "resolved": {
        "evidence": "The reproduction no longer fails",
        "summary": {"change_summary": "Back off between retries"},
        "error_signature": "sig-7d1e",
        "merge_sha": "9f2c1ab",
        "deployed_at": "2026-11-11T10:00:00Z",
        "pr_url": "https://github.com/rite/ritesync/pull/42",
    },
    "pr_opened": {
        "pr_url": "https://github.com/rite/ritesync/pull/42",
        "pr_number": 42,
        "branch": "aegis/fix-loader",
    },
    "done": {
        "pr_url": "https://github.com/rite/ritesync/pull/42",
        "summary": {"change_summary": "Back off between retries", "files": ["loader/extract.py"]},
    },
    "rework": {"round": 2, "cause": "ci_red", "details": {"failed": ["unit"]}},
    "merged": {
        "pr_url": "https://github.com/rite/ritesync/pull/42",
        "merged_by": "octocat",
        "summary": {"change_summary": "Back off between retries"},
    },
    "closed": {"pr_url": "https://github.com/rite/ritesync/pull/42", "closed_by": "octocat"},
    "failed": {"reason": "rounds_exhausted", "detail": "Three rounds were not enough"},
    "step": {
        "stage": "coder",
        "step": 3,
        "tool": "read_file",
        "outcome": "ok",
        "summary": "Read loader/extract.py",
    },
}


def ulid(n: int) -> str:
    """The n-th event id: a valid ULID that sorts by `n`, as the service's ids sort by time."""
    return f"01K{n:023d}"


@dataclass(frozen=True)
class Fix:
    """An approved code fix: the incident, the approval and the work item row."""

    incident_id: str
    incident_key: str
    approval_id: str
    item_id: uuid.UUID
    workflow_id: str
    approver: str = APPROVER
    requester: str = REQUESTER


async def approved_fix(
    session_factory: Factory,
    *,
    status: str = "ACCEPTED",
    work_item_id: str | None = WORK_ITEM,
    with_block: bool = True,
    last_event_id: str | None = None,
    entity: str = "STG_O2C_ORDERS",
    **item_changes: Any,
) -> Fix:
    """An incident whose code fix was approved, as `CodeFixApprovalService.approve` leaves it: the
    work item (in `status`), the CODE_FIX_APPROVED timeline entry and, with `with_block`, the audit
    ledger block the service asks about."""
    incident_id, _ = await raise_incident(session_factory, entity=entity)
    approval_id = uuid.uuid4()
    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
        assert incident is not None
        await session.execute(
            update(Incident)
            .where(Incident.id == incident.id)
            .values(status="AWAITING_CODE_FIX", workflow_id=f"incident:{incident_id}")
        )
        fields: dict[str, Any] = {
            "id": uuid.uuid4(),
            "incident_id": incident.id,
            "approval_id": approval_id,
            "work_item_id": work_item_id,
            "idempotency_key": f"aegis-code-fix:{approval_id}",
            "status": status,
            "round": 1,
            "approver": APPROVER,
            "requester": REQUESTER,
            "approval_reason": "The plan reads right",
            "repository": "rite/ritesync",
            "base_branch": "main",
            "request": {},
            "attempts": 0,
            "last_event_id": last_event_id,
            "last_event_seq": 0 if last_event_id is None else 1,
        } | item_changes
        item = SdlcWorkItem(**fields)
        session.add(item)
        data = {
            "approval_id": str(approval_id),
            "approver": APPROVER,
            "requester": REQUESTER,
            "repository": "rite/ritesync",
            "base_branch": "main",
            "reason": "The plan reads right",
        }
        actor = AuditActor.user(APPROVER)
        await IncidentTimeline(session).append(
            incident.id, "CODE_FIX_APPROVED", actor=actor, data=data, occurred_at=MOMENT
        )
        if with_block:
            await AuditRepository(session).append_block(
                "CODE_FIX_APPROVED",
                {"incident_key": incident.incident_key} | data,
                actor=actor,
                target_type="incident",
                target_id=str(incident.id),
                reason="The plan reads right",
            )
        await session.commit()
        return Fix(
            incident_id=incident_id,
            incident_key=incident.incident_key,
            approval_id=str(approval_id),
            item_id=item.id,
            workflow_id=f"incident:{incident_id}",
        )


def event_body(
    fix: Fix,
    type_: str,
    n: int,
    *,
    data: dict[str, Any] | None = None,
    round_: int = 1,
    work_item_id: str = WORK_ITEM,
    incident_id: str | None = None,
) -> dict[str, Any]:
    """An event as the service delivers it (`EventEnvelope`)."""
    return {
        "event_id": ulid(n),
        "type": type_,
        "work_item_id": work_item_id,
        "client_reference": {
            "incident_id": incident_id or fix.incident_id,
            "approval_id": fix.approval_id,
        },
        "occurred_at": (MOMENT + timedelta(seconds=n)).isoformat(),
        "round": round_,
        "data": EVENT_DATA[type_] if data is None else data,
    }


@dataclass
class SignalLog:
    """What the incident's workflow was told (stands in for the Temporal signal)."""

    sent: list[tuple[str, CodeFixOutcome]] = field(default_factory=list)
    fail: bool = False
    has_workflow: bool = True

    async def __call__(self, workflow_id: str, outcome: CodeFixOutcome) -> bool:
        if self.fail:
            raise ConnectionError("Core is down")
        self.sent.append((workflow_id, outcome))
        return self.has_workflow


@pytest.fixture
def signals() -> SignalLog:
    return SignalLog()


@dataclass
class WatchStarts:
    """The Oversight watches the receiver started (stands in for starting the workflow)."""

    started: list[WatchRequest] = field(default_factory=list)
    fail: bool = False

    async def __call__(self, request: WatchRequest) -> None:
        if self.fail:
            raise ConnectionError("Core is down")
        self.started.append(request)


@dataclass
class Receiver:
    """Posts events to Aegis as the service: signed, with the event id as the token's `jti`."""

    client: SdlcClient
    session_factory: Factory
    watch_starts: WatchStarts = field(default_factory=WatchStarts)

    async def post(self, body: dict[str, Any], **kwargs: Any) -> Response:
        raw = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        token = kwargs.pop("token", None) or self.client.signing.token(
            raw, claims={"jti": body["event_id"]}
        )
        return await self.client.call("POST", "/api/v1/sdlc/events", raw=raw, token=token, **kwargs)

    async def send(self, fix: Fix, type_: str, n: int, **kwargs: Any) -> Response:
        return await self.post(event_body(fix, type_, n, **kwargs))

    async def stored(self) -> list[SdlcEvent]:
        async with self.session_factory() as session:
            rows = await session.scalars(select(SdlcEvent).order_by(SdlcEvent.event_id))
            return list(rows)

    async def item(self, fix: Fix) -> SdlcWorkItem:
        async with self.session_factory() as session:
            row = await session.get(SdlcWorkItem, fix.item_id)
            assert row is not None
            return row

    async def timeline(self, fix: Fix, *types: str) -> list[IncidentEvent]:
        """The incident's timeline entries (of the given types, if any), oldest first."""
        async with self.session_factory() as session:
            stmt = select(IncidentEvent).where(
                IncidentEvent.incident_id == uuid.UUID(fix.incident_id)
            )
            if types:
                stmt = stmt.where(IncidentEvent.type.in_(types))
            return list(await session.scalars(stmt.order_by(IncidentEvent.seq)))

    async def ledger(self, event_type: str) -> int:
        async with self.session_factory() as session:
            return int(
                await session.scalar(
                    select(func.count())
                    .select_from(AuditBlock)
                    .where(AuditBlock.event_type == event_type)
                )
                or 0
            )


@pytest.fixture
async def receiver(
    sdlc: SdlcClient, session_factory: Factory, signals: SignalLog
) -> AsyncGenerator[Receiver, None]:
    """The events route, with the receiver on the test database and the signal to the workflow
    recorded in `signals`."""
    made = Receiver(sdlc, session_factory)
    app.dependency_overrides[get_event_service] = lambda: EventService(
        session_factory, signaller=signals, watch_starter=made.watch_starts
    )
    try:
        yield made
    finally:
        app.dependency_overrides.pop(get_event_service, None)
