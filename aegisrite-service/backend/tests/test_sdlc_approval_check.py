"""GET /api/v1/sdlc/approvals/{id} (story S6): does the ledger record this approval?

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import hashlib
import uuid
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from tests.sdlc_helpers import (  # noqa: F401  (the fixtures)
    SdlcClient,
    gateways,
    jwks_source,
    sdlc,
    signing,
)
from tests.sdlc_s7_helpers import APPROVER, REQUESTER, Fix, approved_fix

pytestmark = pytest.mark.usefixtures("seeded_catalog")
Factory = async_sessionmaker[AsyncSession]


def path(approval_id: str) -> str:
    return f"/api/v1/sdlc/approvals/{approval_id}"


async def tamper(factory: Factory, where: str) -> None:
    """Change a ledger block's payload (the table refuses it; the trigger is set aside for the
    transaction, as conftest does to empty the ledger)."""
    async with factory() as session:
        await session.execute(text("SET LOCAL session_replication_role = replica"))
        await session.execute(
            text("UPDATE audit_blocks SET payload = CAST(:p AS jsonb) WHERE " + where).bindparams(
                p='{"x": 1}'
            )
        )
        await session.commit()


async def answer(sdlc: SdlcClient, fix: Fix) -> bool:  # noqa: F811
    response = await sdlc.call("GET", path(fix.approval_id))
    assert response.status_code == 200, response.text
    return bool(response.json()["data"]["recorded_in_ledger"])


async def test_a_recorded_approval_answers_true_with_its_people(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    request: dict[str, Any] = {
        "repository": {"host": "github", "owner": "rite", "name": "ritesync"},
        "base_branch": "main",
        "plan_id": str(uuid.uuid4()),
        "diagnosis_id": str(uuid.uuid4()),
        "environment": "PROD",
        "acceptance_check": "The fault is fixed when rule R1 no longer fires.",
    }
    fix = await approved_fix(session_factory, request=request)
    response = await sdlc.call("GET", path(fix.approval_id))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data == {
        "approval_id": fix.approval_id,
        "incident_id": fix.incident_id,
        "approver": APPROVER,
        "requester": REQUESTER,
        "recorded_in_ledger": True,
        # what was approved: the facts a caller must match against its own request
        "repository": request["repository"],
        "base_branch": request["base_branch"],
        "plan_id": request["plan_id"],
        "diagnosis_id": request["diagnosis_id"],
        "environment": request["environment"],
        "acceptance_check_sha256": hashlib.sha256(request["acceptance_check"].encode()).hexdigest(),
    }


@pytest.mark.parametrize("ref", [str(uuid.uuid4()), "not-a-uuid"])
async def test_an_unknown_approval_is_404(
    sdlc: SdlcClient,  # noqa: F811
    ref: str,
) -> None:
    response = await sdlc.call("GET", path(ref))
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "approval_not_found"


async def test_a_missing_block_answers_false(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory, with_block=False)
    assert await answer(sdlc, fix) is False


async def test_an_altered_earlier_block_answers_false(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory)
    assert await answer(sdlc, fix) is True
    await tamper(session_factory, "sequence_number = 0")
    assert await answer(sdlc, fix) is False


async def test_an_altered_own_block_answers_false(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory)
    await tamper(session_factory, "event_type = 'CODE_FIX_APPROVED'")
    assert await answer(sdlc, fix) is False


async def test_damage_after_the_block_does_not_matter(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory)
    await approved_fix(session_factory, entity="STG_O2C_LINES", work_item_id="wi-0002")
    await tamper(
        session_factory, "sequence_number = (SELECT max(sequence_number) FROM audit_blocks)"
    )
    assert await answer(sdlc, fix) is True


async def test_replay_body_mismatch_and_wrong_audience_are_401(
    sdlc: SdlcClient,  # noqa: F811
    session_factory: Factory,
) -> None:
    fix = await approved_fix(session_factory)
    token = sdlc.signing.token(b"")
    assert (await sdlc.call("GET", path(fix.approval_id), token=token)).status_code == 200
    again = await sdlc.call("GET", path(fix.approval_id), token=token)
    assert again.status_code == 401 and again.json()["error"]["code"] == "replayed"
    other = await sdlc.call("GET", path(fix.approval_id), token=sdlc.signing.token(b"x"))
    assert other.status_code == 401 and other.json()["error"]["code"] == "body_mismatch"
    wrong = sdlc.signing.token(b"", claims={"aud": "other"})
    audience = await sdlc.call("GET", path(fix.approval_id), token=wrong)
    assert audience.status_code == 401 and audience.json()["error"]["code"] == "wrong_audience"
