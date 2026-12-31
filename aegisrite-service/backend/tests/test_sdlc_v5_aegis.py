"""SDLC v5, Aegis side (task A3): the gateway as the only peer, "Confirm resolved" for an
environment issue, and the pull request link ("View on GitHub").

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import uuid
from typing import Any

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.audit import AuditBlock
from app.models.sdlc import SdlcWorkItem
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.sdlc.client import SdlcClient
from app.sdlc.jws import verify_token
from app.sdlc.proxy import pr_number_of
from tests.fake_knowledge import FakeKnowledgeAdmin
from tests.helpers import auth_headers
from tests.incident_helpers import raise_incident, timeline_types
from tests.sdlc_s8_helpers import (  # noqa: F401  (the fixtures)
    WORK_ITEM_ID,
    FakeService,
    add_work_item,
    fake_service,
    service_client,
)

Rows = async_sessionmaker[AsyncSession]
WI = f"/v1/work-items/{WORK_ITEM_ID}"
PR_URL = "https://github.com/rite/ritesync/pull/42"
SECRET = "Hunter2Secret!"
DB = pytest.mark.usefixtures("seeded_catalog", "service_client")


def path_of(incident_id: str) -> str:
    return f"/api/v1/incidents/{incident_id}/sdlc/environment-resolved"


def code_of(response: httpx.Response) -> str:
    return str(response.json()["error"]["code"])


async def incident(rows: Rows) -> str:
    incident_id, _ = await raise_incident(rows, entity=f"TBL_{uuid.uuid4().hex[:8].upper()}")
    return incident_id


async def environment_issue(rows: Rows, incident_id: str) -> None:
    """The service's `environment_issue` event as it is on the timeline."""
    async with rows() as session:
        await IncidentTimeline(session).append(
            uuid.UUID(incident_id),
            "CODE_FIX_ENVIRONMENT_ISSUE",
            actor=AuditActor.system("sdlc"),
            data={
                "summary": "The staging database ran out of disk",
                "suggested_fix": "Grow the data volume and vacuum",
                "evidence": "no space left on device",
            },
        )
        await session.commit()


# --- the gateway as the only peer: settings only ---


def test_the_gateway_needs_only_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "sdlc_service_url", "http://sdlc-public-api:8080")
    monkeypatch.setattr(settings, "sdlc_service_id", "public-api")
    monkeypatch.setattr(settings, "sdlc_inbound_issuer", "public-api")
    monkeypatch.setattr(settings, "sdlc_client_id", "aegis")
    assert settings.sdlc_inbound_issuer_id == "public-api"
    assert settings.sdlc_inbound_audience_id == "aegis"


def test_the_inbound_issuer_is_independent_of_the_outbound_audience(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "sdlc_service_id", "outbound-aud")
    monkeypatch.setattr(settings, "sdlc_inbound_issuer", "public-api")
    assert settings.sdlc_inbound_issuer_id == "public-api"
    monkeypatch.setattr(settings, "sdlc_inbound_issuer", "")
    assert settings.sdlc_inbound_issuer_id == "outbound-aud"  # unset: the old default holds


async def test_outbound_calls_are_signed_for_the_gateway(
    fake_service: FakeService, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "sdlc_service_url", "http://gateway.test")
    monkeypatch.setattr(settings, "sdlc_service_id", "public-api")
    monkeypatch.setattr(settings, "sdlc_inbound_issuer", "public-api")
    client = SdlcClient.from_settings(
        signer=lambda: fake_service.signer, transport=httpx.MockTransport(fake_service.handle)
    )
    fake_service.reply("GET", "/v1/work-items/x", {})
    await client.get("/v1/work-items/x")
    (seen,) = fake_service.seen
    claims = verify_token(
        seen.authorization.removeprefix("Bearer "),
        {"keys": [fake_service.signer.public_jwk()]},
        issuer=settings.sdlc_client_id,
        audience="public-api",
        body=b"",
        max_lifetime=60,
        skew=30,
    )
    assert claims.iss == settings.sdlc_client_id


# --- Confirm resolved ---


@DB
async def test_confirm_resolved_closes_records_and_writes_the_knowledge_base(
    db_client: AsyncClient,
    session_factory: Rows,
    fake_service: FakeService,
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="ENVIRONMENT_ISSUE")
    await environment_issue(session_factory, incident_id)
    fake_service.reply("POST", f"{WI}/environment-resolved", {"id": WORK_ITEM_ID}, status=202)
    headers = await auth_headers(db_client, "Operator", email="ana@aegis.test")
    note = f"Grew the disk, password={SECRET}"
    response = await db_client.post(path_of(incident_id), json={"note": note}, headers=headers)
    assert response.status_code == 200, response.text
    (seen,) = fake_service.seen
    fake_service.claims(seen)
    assert seen.json == {"by": "ana@aegis.test", "note": note}
    assert "CODE_FIX_ENVIRONMENT_RESOLVED" in await timeline_types(session_factory, incident_id)
    async with session_factory() as session:
        block = await session.scalar(
            select(AuditBlock).where(
                AuditBlock.event_type == "CODE_FIX_ENVIRONMENT_RESOLVED",
                AuditBlock.target_id == incident_id,
            )
        )
    assert block is not None
    assert SECRET not in str(block.payload)
    [entry] = fake_kb.fixes
    assert entry["fix_id"].endswith("-environment")
    assert "ran out of disk" in entry["root_cause"]
    assert "Grow the data volume" in entry["resolution"]
    assert "Grew the disk" in entry["resolution"]
    assert SECRET not in entry["resolution"]
    assert entry["resolution_type"] == "manual"


@DB
async def test_confirm_resolved_needs_an_environment_issue(
    db_client: AsyncClient,
    session_factory: Rows,
    fake_service: FakeService,
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="CODING")
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.post(path_of(incident_id), json={}, headers=headers)
    assert response.status_code == 409
    assert code_of(response) == "NOT_ENVIRONMENT_ISSUE"
    assert fake_service.seen == []
    assert fake_kb.fixes == []
    assert "CODE_FIX_ENVIRONMENT_RESOLVED" not in await timeline_types(session_factory, incident_id)


@DB
async def test_a_knowledge_base_failure_does_not_fail_the_confirmation(
    db_client: AsyncClient,
    session_factory: Rows,
    fake_service: FakeService,
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="ENVIRONMENT_ISSUE")
    fake_kb.down = True
    fake_service.reply("POST", f"{WI}/environment-resolved", {"id": WORK_ITEM_ID}, status=202)
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.post(path_of(incident_id), json={}, headers=headers)
    assert response.status_code == 200, response.text
    assert fake_kb.fixes == []
    assert "CODE_FIX_ENVIRONMENT_RESOLVED" in await timeline_types(session_factory, incident_id)


@DB
async def test_the_services_refusal_is_shown_and_nothing_is_recorded(
    db_client: AsyncClient,
    session_factory: Rows,
    fake_service: FakeService,
    fake_kb: FakeKnowledgeAdmin,
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="ENVIRONMENT_ISSUE")
    fake_service.reply(
        "POST", f"{WI}/environment-resolved", status=409, code="not_environment_issue"
    )
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.post(path_of(incident_id), json={}, headers=headers)
    assert response.status_code == 409
    assert fake_kb.fixes == []
    assert "CODE_FIX_ENVIRONMENT_RESOLVED" not in await timeline_types(session_factory, incident_id)


@DB
async def test_a_reader_cannot_confirm(
    db_client: AsyncClient, session_factory: Rows, fake_service: FakeService
) -> None:
    incident_id = await incident(session_factory)
    await add_work_item(session_factory, incident_id, status="ENVIRONMENT_ISSUE")
    headers = await auth_headers(db_client, "Viewer")
    response = await db_client.post(path_of(incident_id), json={}, headers=headers)
    assert response.status_code == 403
    assert fake_service.seen == []


# --- View on GitHub ---


@DB
async def test_the_summary_exposes_the_pull_request_link_and_number(
    db_client: AsyncClient, session_factory: Rows
) -> None:
    incident_id = await incident(session_factory)
    row_id = await add_work_item(session_factory, incident_id, status="DONE")
    async with session_factory() as session:
        item: Any = await session.get(SdlcWorkItem, row_id)
        item.mr_url = PR_URL
        await session.commit()
    headers = await auth_headers(db_client, "Operator")
    response = await db_client.get(f"/api/v1/incidents/{incident_id}/code", headers=headers)
    data = response.json()["data"]
    assert data["pr_url"] == PR_URL == data["mr_url"]
    assert data["pr_number"] == 42


def test_pr_number_reads_a_github_link() -> None:
    assert pr_number_of(PR_URL) == 42
    assert pr_number_of(PR_URL + "/files") == 42
    assert pr_number_of("https://example.test/x") is None
    assert pr_number_of(None) is None
