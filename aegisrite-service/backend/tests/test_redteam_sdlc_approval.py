"""Red-team repros for the code-fix approval flow. Each asserts the SAFE behaviour and is marked
xfail(strict=True) while the bug exists."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.sdlc import SdlcWorkItem
from tests.helpers import auth_headers
from tests.sdlc_helpers import (  # noqa: F401  (the fixtures)
    SdlcClient,
    gateways,
    jwks_source,
    sdlc,
    signing,
)
from tests.sdlc_s5_helpers import (  # noqa: F401  (the fixtures)
    GOOD_REASON,
    FakeSdlcService,
    approve_path,
    awaiting_code_fix,
    code_fix_wiring,
    fake_service,
    sdlc_settings,
)
from tests.sdlc_s7_helpers import APPROVER, approved_fix

pytestmark = pytest.mark.usefixtures("seeded_catalog")
Factory = async_sessionmaker[AsyncSession]


@pytest.mark.xfail(strict=True, reason="redteam: RT-APR-01 ledger approver not compared to row")
async def test_check_does_not_confirm_a_row_whose_approver_differs_from_the_ledger(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory)
    async with session_factory() as session:
        await session.execute(
            update(SdlcWorkItem)
            .where(SdlcWorkItem.id == fix.item_id)
            .values(approver="mallory@aegis.test", requester="nobody@aegis.test")
        )
        await session.commit()
    response = await sdlc.call("GET", f"/api/v1/sdlc/approvals/{fix.approval_id}")
    data = response.json()["data"]
    # Safe: either not confirmed, or the people reported are the ledger's.
    assert data["recorded_in_ledger"] is False or data["approver"] == APPROVER


@pytest.mark.xfail(strict=True, reason="redteam: RT-APR-02 padded e-mail passes four-eyes")
async def test_padded_email_of_the_planner_cannot_approve(
    db_client: AsyncClient,
    session_factory: Factory,
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    headers = await auth_headers(db_client, "Operator", email="planner@aegis.test ")
    response = await db_client.post(approve_path(incident_id), json=GOOD_REASON, headers=headers)
    assert response.status_code != 202, response.text


async def test_two_approvers_at_once_make_one_work_item(
    db_client: AsyncClient,
    session_factory: Factory,
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    h1 = await auth_headers(db_client, "Operator", email="a1@aegis.test")
    h2 = await auth_headers(db_client, "Admin", email="a2@aegis.test")
    r = await asyncio.gather(
        db_client.post(approve_path(incident_id), json=GOOD_REASON, headers=h1),
        db_client.post(approve_path(incident_id), json=GOOD_REASON, headers=h2),
    )
    assert sorted(x.status_code for x in r) == [202, 409], [x.text for x in r]
    async with session_factory() as session:
        rows = list(
            await session.scalars(
                select(SdlcWorkItem).where(SdlcWorkItem.incident_id == uuid.UUID(incident_id))
            )
        )
    assert len(rows) == 1


# RT-APR-03, fixed: approving needs a sign-in within the last 15 minutes (STEP_UP_REQUIRED).
async def test_stale_entra_session_cannot_approve(
    db_client: AsyncClient,
    session_factory: Factory,
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    headers = await auth_headers(
        db_client,
        "Operator",
        email="approver@aegis.test",
        auth_time=datetime.now(UTC) - timedelta(days=2),
        provider="entra",
    )
    response = await db_client.post(approve_path(incident_id), json=GOOD_REASON, headers=headers)
    assert response.status_code == 401, response.text
