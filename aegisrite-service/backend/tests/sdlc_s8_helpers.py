"""Fixtures for the console proxy tests (story S8): a fake SDLC Service behind httpx's mock
transport, the client Aegis uses to reach it, and work items to read."""

import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.code_fix import get_sdlc_client
from app.executor.signing import LocalKeySigner
from app.main import app
from app.models.sdlc import SdlcEvent, SdlcWorkItem
from app.sdlc.client import SdlcClient
from app.sdlc.jws import Claims, verify_token
from tests.mock_product import make_signer

SERVICE_URL = "http://sdlc.test"
CLIENT_ID = "aegis"
SERVICE_ID = "aegis-sdlc"
WORK_ITEM_ID = "wi_01JABCDEF"


@dataclass
class Seen:
    """One request the fake service received."""

    method: str
    path: str
    query: dict[str, str]
    body: bytes
    authorization: str
    raw_path: str = ""

    @property
    def json(self) -> Any:
        return json.loads(self.body)


@dataclass
class FakeService:
    """The SDLC Service as far as the proxy sees it: answers by method and path, and notes every
    request. A path nobody set up answers 404 `not_found`."""

    signer: LocalKeySigner
    seen: list[Seen] = field(default_factory=list)
    replies: dict[tuple[str, str], httpx.Response] = field(default_factory=dict)
    raises: Exception | None = None

    def reply(
        self, method: str, path: str, data: Any = None, *, status: int = 200, code: str = ""
    ) -> None:
        """Answer `method path` with `data` in the envelope, or (with `code`) with that error."""
        body: dict[str, Any] = (
            {"success": False, "data": None, "error": {"code": code, "message": f"{code} said"}}
            if code
            else {"success": True, "data": data, "error": None}
        )
        self.replies[(method, path)] = httpx.Response(status, json=body)

    def raw(self, method: str, path: str, response: httpx.Response) -> None:
        self.replies[(method, path)] = response

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(
            Seen(
                request.method,
                request.url.path,
                dict(request.url.params),
                request.content,
                request.headers.get("authorization", ""),
                request.url.raw_path.decode().split("?")[0],
            )
        )
        if self.raises is not None:
            raise self.raises
        found = self.replies.get((request.method, request.url.path))
        if found is None:
            return httpx.Response(
                404,
                json={
                    "success": False,
                    "data": None,
                    "error": {"code": "not_found", "message": "x"},
                },
            )
        return found

    def claims(self, seen: Seen) -> Claims:
        """What the service's own check of the request's token says (raises if it is invalid)."""
        scheme, _, token = seen.authorization.partition(" ")
        assert scheme == "Bearer"
        return verify_token(
            token,
            {"keys": [self.signer.public_jwk()]},
            issuer=CLIENT_ID,
            audience=SERVICE_ID,
            body=seen.body,
            max_lifetime=60,
            skew=30,
        )

    def sent(self, method: str, path: str) -> list[Seen]:
        return [s for s in self.seen if (s.method, s.path) == (method, path)]


@pytest.fixture
def fake_service() -> FakeService:
    return FakeService(make_signer())


@pytest.fixture
def service_client(fake_service: FakeService) -> Iterator[SdlcClient]:
    """Aegis's client for the service, wired to `fake_service` and used by the code-fix routes."""
    client = SdlcClient(
        base_url=SERVICE_URL,
        client_id=CLIENT_ID,
        service_id=SERVICE_ID,
        timeout=2,
        signer=lambda: fake_service.signer,
        transport=httpx.MockTransport(fake_service.handle),
    )
    app.dependency_overrides[get_sdlc_client] = lambda: client
    try:
        yield client
    finally:
        app.dependency_overrides.pop(get_sdlc_client, None)


async def add_work_item(
    session_factory: async_sessionmaker[AsyncSession],
    incident_id: str,
    *,
    status: str = "CODING",
    work_item_id: str | None = WORK_ITEM_ID,
    open_question: dict[str, Any] | None = None,
    steps: int = 0,
) -> uuid.UUID:
    """A code fix of the incident in `status`, with `steps` stored `step` events. Returns its id."""
    row_id = uuid.uuid4()
    async with session_factory() as session:
        session.add(
            SdlcWorkItem(
                id=row_id,
                incident_id=uuid.UUID(incident_id),
                approval_id=uuid.uuid4(),
                work_item_id=work_item_id,
                idempotency_key=f"key-{uuid.uuid4().hex}",
                status=status,
                approver="approver@aegis.test",
                requester="requester@aegis.test",
                approval_reason="The fix is small and tested",
                repository="rite/ritesync",
                base_branch="main",
                request={},
                open_question=open_question,
            )
        )
        await session.flush()
        for n in range(steps):
            session.add(
                SdlcEvent(
                    event_id=f"01J{n:023d}",
                    sdlc_work_item_id=row_id,
                    type="step",
                    round=1,
                    occurred_at=datetime(2026, 11, 3, 9, n, tzinfo=UTC),
                    received_at=datetime(2026, 11, 3, 9, n, tzinfo=UTC),
                    payload={
                        "round": 1,
                        "occurred_at": f"2026-11-03T09:0{n}:00Z",
                        "data": {
                            "stage": "coding",
                            "step": n + 1,
                            "tool": "read_file" if n % 2 == 0 else None,
                            "summary": f"step {n + 1}",
                            "outcome": "ok",
                        },
                    },
                    outcome="applied",
                    signal_state="none",
                )
            )
        await session.commit()
    return row_id
