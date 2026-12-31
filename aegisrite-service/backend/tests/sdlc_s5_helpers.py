"""Shared pieces for the code-fix approval and outbound-client tests (story S5): a fake SDLC
Service that verifies Aegis's signed request with the service's own verifier (`app.sdlc.jws`),
an incident waiting for a code fix, and the settings and dependency wiring that point the approve
route at the fake.

Fixtures are imported by the test files (`# noqa: F401`), as the other helper modules do.
"""

import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1 import code_fix
from app.core.config import SdlcRepository as RepositoryConfig
from app.core.config import settings
from app.executor.signing import LocalKeySigner
from app.main import app
from app.models.decision import ActionDecision
from app.models.incident import Incident
from app.sdlc.client import SdlcClient
from app.sdlc.jws import Claims, TokenError, verify_token
from tests.incident_helpers import raise_incident
from tests.mock_product import make_signer

SERVICE_URL = "http://sdlc.test"
PRODUCT = "RITESYNC"
OWNER, REPO_NAME, BASE = "rite-digital", "ritesync", "main"
CODE_CHANGE = "The retry loop in loader/extract.py never backs off."
NOW = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)


@dataclass
class Seen:
    """One request the fake service received."""

    method: str
    path: str
    headers: dict[str, str]
    body: bytes
    claims: Claims | None = None
    auth_error: str | None = None
    header: dict[str, Any] = field(default_factory=dict)

    @property
    def json(self) -> dict[str, Any]:
        loaded = json.loads(self.body)
        assert isinstance(loaded, dict)
        return loaded


def envelope(data: Any = None, *, code: str | None = None, message: str = "") -> dict[str, Any]:
    """The service's `{"success", "data", "error"}` envelope."""
    if code is None:
        return {"success": True, "data": data, "error": None}
    return {
        "success": False,
        "data": None,
        "error": {"code": code, "message": message, "details": None},
    }


class FakeSdlcService:
    """The SDLC Service as a transport: checks the token like the service does, stores work items
    by `Idempotency-Key` (202 first, 200 for the same key and body, 409 for another body) and can
    be told to be down or to answer something else. `script` holds the next answers to give, as an
    exception to raise or a `(status, json)` pair; when it is empty the real behaviour applies."""

    def __init__(self, signer: LocalKeySigner) -> None:
        self.signer = signer
        self.requests: list[Seen] = []
        self.script: list[Exception | tuple[int, Any]] = []
        self.stored: dict[str, tuple[bytes, str]] = {}
        self.verify = True
        # Answers to lose after storing the work item (the service got it; the reply never came).
        self.lose_answers = 0

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def down(self, times: int = 1) -> None:
        """The next `times` calls cannot reach the service."""
        self.script.extend(httpx.ConnectError("refused") for _ in range(times))

    def answer(self, status_code: int, body: Any, times: int = 1) -> None:
        self.script.extend((status_code, body) for _ in range(times))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        seen = Seen(
            method=request.method,
            path=request.url.path,
            headers={k.lower(): v for k, v in request.headers.items()},
            body=request.content,
        )
        self.requests.append(seen)
        if self.script:
            step = self.script.pop(0)
            if isinstance(step, Exception):
                raise step
            return httpx.Response(step[0], json=step[1])
        bearer = seen.headers.get("authorization", "")
        if self.verify:
            try:
                seen.claims = verify_token(
                    bearer.removeprefix("Bearer "),
                    {"keys": [self.signer.public_jwk()]},
                    issuer=settings.sdlc_client_id,
                    audience=settings.sdlc_service_id,
                    body=request.content,
                    max_lifetime=60,
                    skew=30,
                )
            except TokenError as exc:
                seen.auth_error = exc.code
                return httpx.Response(401, json=envelope(code=exc.code, message="refused"))
        key = seen.headers.get("idempotency-key", "")
        if request.method == "POST" and seen.path == "/v1/work-items":
            if key in self.stored:
                body, work_item_id = self.stored[key]
                if body != request.content:
                    return httpx.Response(
                        409, json=envelope(code="idempotency_conflict", message="other request")
                    )
                return httpx.Response(200, json=envelope(self._item(work_item_id)))
            work_item_id = str(uuid.uuid4())
            self.stored[key] = (request.content, work_item_id)
            if self.lose_answers:
                self.lose_answers -= 1
                raise httpx.ReadTimeout("the answer was lost")
            return httpx.Response(202, json=envelope(self._item(work_item_id)))
        return httpx.Response(404, json=envelope(code="not_found", message="no such route"))

    @staticmethod
    def _item(work_item_id: str) -> dict[str, Any]:
        return {"id": work_item_id, "status": "RECEIVED"}

    def posts(self) -> list[Seen]:
        return [r for r in self.requests if r.method == "POST" and r.path == "/v1/work-items"]


def make_client(service: FakeSdlcService, **changes: Any) -> SdlcClient:
    """An `SdlcClient` for the fake service, with the settings' ids."""
    arguments: dict[str, Any] = {
        "base_url": SERVICE_URL,
        "client_id": settings.sdlc_client_id,
        "service_id": settings.sdlc_service_id,
        "timeout": 5.0,
        "signer": lambda: service.signer,
        "transport": service.transport,
    }
    return SdlcClient(**(arguments | changes))


@pytest.fixture
def fake_service() -> FakeSdlcService:
    return FakeSdlcService(make_signer("aegis-s5-test"))


@pytest.fixture
def sdlc_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """SDLC_SERVICE_URL set and RITESYNC mapped to a repository."""
    monkeypatch.setattr(settings, "sdlc_service_url", SERVICE_URL)
    monkeypatch.setattr(
        settings,
        "sdlc_repositories",
        {PRODUCT: RepositoryConfig(owner=OWNER, name=REPO_NAME, base_branch=BASE)},
    )
    yield


@pytest.fixture
def code_fix_wiring(
    monkeypatch: pytest.MonkeyPatch,
    fake_service: FakeSdlcService,
    session_factory: async_sessionmaker[AsyncSession],
    sdlc_settings: None,
) -> Iterator[FakeSdlcService]:
    """The approve route sends through the fake service, and its immediate send uses the test
    database's sessions (not the app's own engine)."""
    monkeypatch.setattr(code_fix, "async_session_factory", session_factory)
    app.dependency_overrides[code_fix.get_sdlc_client] = lambda: make_client(fake_service)
    try:
        yield fake_service
    finally:
        app.dependency_overrides.pop(code_fix.get_sdlc_client, None)


async def awaiting_code_fix(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    status: str = "AWAITING_CODE_FIX",
    requested_by: str | None = "planner@aegis.test",
    kind: str | None = "code_change_needed",
    product: str | None = None,
    detection_actor: str | None = None,
    entity: str | None = None,
) -> str:
    """An incident in `status` with a code-change proposal. `raise_incident` has an operator raise
    it (`operator@aegis.test`), unless `detection_actor` says otherwise. Returns its id."""
    changes: dict[str, Any] = {}
    if detection_actor is not None:
        changes["actor"] = detection_actor
    if entity is not None:
        changes["entity"] = entity
    incident_id, _ = await raise_incident(session_factory, **changes)
    async with session_factory() as session:
        values: dict[str, Any] = {"status": status}
        if product is not None:
            values["product"] = product
        await session.execute(
            update(Incident).where(Incident.id == uuid.UUID(incident_id)).values(**values)
        )
        session.add(
            ActionDecision(
                id=uuid.uuid4(),
                incident_id=uuid.UUID(incident_id),
                decision_seq=1,
                agent_key="planning",
                entity="STG_O2C_ORDERS",
                phase="proposal",
                outcome="NO_ACTION",
                check_no=0,
                reason="code_change_needed",
                policy_version="test",
                evaluated_at=NOW + timedelta(minutes=1),
                latency_ms=5,
                plan_kind=kind,
                code_change=CODE_CHANGE,
                round=1,
                requested_by=requested_by,
            )
        )
        await session.commit()
    return incident_id


def approve_path(incident_id: str) -> str:
    return f"/api/v1/incidents/{incident_id}/code-fix:approve"


def reject_path(incident_id: str) -> str:
    return f"/api/v1/incidents/{incident_id}/code-fix:reject"


GOOD_REASON = {"reason": "The retry loop needs a backoff"}
