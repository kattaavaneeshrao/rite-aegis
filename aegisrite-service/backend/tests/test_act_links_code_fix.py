"""Approving or rejecting a code fix from a Teams card or email (app.api.v1.act).

The link runs the console's own approve and reject endpoints as the signed-in person, so the
second-person rule (not whoever raised the incident or asked for the plan) and the work item sent
to the SDLC Service are the console's. Database tests: skipped without TEST_DATABASE_URL.
"""

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.act import get_act_signer
from app.executor.signing import LocalKeySigner
from app.main import app
from app.models.act_link import ActLink
from app.models.sdlc import SdlcWorkItem
from app.notifications import actlinks
from tests.helpers import auth_headers
from tests.incident_helpers import timeline_types
from tests.mock_product import make_signer
from tests.sdlc_s5_helpers import (  # noqa: F401  (the fixtures)
    GOOD_REASON,
    FakeSdlcService,
    awaiting_code_fix,
    code_fix_wiring,
    fake_service,
    sdlc_settings,
)

Rows = async_sessionmaker[AsyncSession]
pytestmark = pytest.mark.usefixtures("seeded_catalog")
RAISER = "operator@aegis.test"  # who `raise_incident` has raise the incident
PLANNER = "planner@aegis.test"
CONFIRM = "/api/v1/act-links:confirm"
RESOLVE = "/api/v1/act-links:resolve"


@pytest.fixture
def signer() -> Iterator[LocalKeySigner]:
    key = make_signer("act-test-2")
    app.dependency_overrides[get_act_signer] = lambda: key
    try:
        yield key
    finally:
        app.dependency_overrides.pop(get_act_signer, None)


def code_of(response: Response) -> str:
    return str(response.json()["error"]["code"])


async def link(factory: Rows, key: LocalKeySigner, action: str, incident_id: str) -> str:
    async with factory() as session:
        token = await actlinks.mint(
            session,
            key,
            action=action,
            subject=incident_id,
            incident_id=incident_id,
            channel="email",
            now=datetime.now(UTC),
        )
        await session.commit()
    return token


async def used(factory: Rows, key: LocalKeySigner, token: str) -> bool:
    async with factory() as session:
        row = await session.get(ActLink, actlinks.read(token, key).nonce)
        assert row is not None
        return row.used_at is not None


async def items(factory: Rows, incident_id: str) -> list[SdlcWorkItem]:
    async with factory() as session:
        return list(
            await session.scalars(
                select(SdlcWorkItem).where(SdlcWorkItem.incident_id == uuid.UUID(incident_id))
            )
        )


async def test_approving_a_code_fix_from_a_link_sends_the_work_item_once(
    db_client: AsyncClient,
    session_factory: Rows,
    signer: LocalKeySigner,
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    token = await link(session_factory, signer, "codefix.approve", incident_id)
    headers = await auth_headers(db_client, "Operator", email="approver@aegis.test")

    shown = await db_client.post(RESOLVE, json={"token": token}, headers=headers)
    assert shown.status_code == 200, shown.text
    data = shown.json()["data"]
    assert (data["verb"], data["channel"]) == ("Approve the code fix", "email")
    assert data["lines"] and "retry loop" in data["lines"][0]
    assert await items(session_factory, incident_id) == []  # resolving acts on nothing

    response = await db_client.post(CONFIRM, json={"token": token, **GOOD_REASON}, headers=headers)
    assert response.status_code == 200, response.text
    [item] = await items(session_factory, incident_id)
    assert (item.approver, item.approval_reason) == ("approver@aegis.test", GOOD_REASON["reason"])
    assert len(code_fix_wiring.posts()) == 1
    assert "CODE_FIX_APPROVED" in await timeline_types(session_factory, incident_id)
    assert await used(session_factory, signer, token)

    again = await db_client.post(CONFIRM, json={"token": token, **GOOD_REASON}, headers=headers)
    assert (again.status_code, code_of(again)) == (409, "ACT_LINK_USED")
    assert len(await items(session_factory, incident_id)) == 1


@pytest.mark.parametrize("who", [RAISER, PLANNER])
async def test_whoever_raised_or_planned_cannot_approve_and_the_link_is_kept(
    db_client: AsyncClient,
    session_factory: Rows,
    signer: LocalKeySigner,
    code_fix_wiring: FakeSdlcService,
    who: str,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    token = await link(session_factory, signer, "codefix.approve", incident_id)
    headers = await auth_headers(db_client, "Operator", email=who)
    response = await db_client.post(CONFIRM, json={"token": token, **GOOD_REASON}, headers=headers)
    assert (response.status_code, code_of(response)) == (403, "SELF_APPROVAL")
    assert await items(session_factory, incident_id) == []
    assert code_fix_wiring.posts() == []
    assert not await used(session_factory, signer, token)


async def test_rejecting_a_code_fix_from_a_link_and_a_wrong_state(
    db_client: AsyncClient,
    session_factory: Rows,
    signer: LocalKeySigner,
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    token = await link(session_factory, signer, "codefix.reject", incident_id)
    headers = await auth_headers(db_client, "Operator", email="approver@aegis.test")
    response = await db_client.post(
        CONFIRM, json={"token": token, "reason": "Too risky"}, headers=headers
    )
    assert response.status_code == 200, response.text
    assert "CODE_FIX_REJECTED" in await timeline_types(session_factory, incident_id)
    assert code_fix_wiring.posts() == []

    # An incident that is not waiting for a code fix: the console's 409, and the link is given back.
    other = await awaiting_code_fix(session_factory, status="INVESTIGATING", entity="STG_OTHER")
    stale = await link(session_factory, signer, "codefix.approve", other)
    response = await db_client.post(CONFIRM, json={"token": stale, **GOOD_REASON}, headers=headers)
    assert response.status_code == 409
    assert not await used(session_factory, signer, stale)
