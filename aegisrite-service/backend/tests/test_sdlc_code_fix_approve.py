"""POST /incidents/{id}/code-fix:approve and :reject (story S5).

Approving writes one audit ledger block, one timeline entry and one work item row in a single
transaction, then sends the signed work item to the SDLC Service (here a fake that checks the
token with the service's own verifier). The send is retried when the service is down and never
creates a second work item (same Idempotency-Key and body).

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import asyncio
import base64
import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.audit import AuditBlock
from app.models.incident import Incident
from app.models.incident_event import IncidentEvent
from app.models.sdlc import SUBMIT_FAILED, SUBMITTING, SdlcWorkItem
from app.repositories.audit_repo import AuditRepository
from app.schemas.auth import CurrentUser
from app.sdlc.approvals import CodeFixApprovalService
from app.sdlc.jws import body_hash
from app.sdlc.submit import Submitter
from tests.helpers import auth_headers
from tests.sdlc_s5_helpers import (  # noqa: F401  (the fixtures)
    BASE,
    CODE_CHANGE,
    GOOD_REASON,
    OWNER,
    REPO_NAME,
    FakeSdlcService,
    approve_path,
    awaiting_code_fix,
    code_fix_wiring,
    fake_service,
    make_client,
    reject_path,
    sdlc_settings,
)

pytestmark = pytest.mark.usefixtures("seeded_catalog")

APPROVER = "approver@aegis.test"
OTHER_APPROVER = "other.approver@aegis.test"
PLANNER = "planner@aegis.test"
RAISER = "operator@aegis.test"  # who `raise_incident` has raise the incident


def code_of(response: Response) -> str:
    return str(response.json()["error"]["code"])


async def approve(
    client: AsyncClient,
    incident_id: str,
    *,
    email: str = APPROVER,
    role: str = "Operator",
    auth_time: datetime | None = None,
    body: dict[str, object] | None = None,
) -> Response:
    headers = await auth_headers(client, role, email=email, auth_time=auth_time)
    return await client.post(
        approve_path(incident_id), json=GOOD_REASON if body is None else body, headers=headers
    )


async def reject(
    client: AsyncClient,
    incident_id: str,
    *,
    email: str = APPROVER,
    role: str = "Operator",
    auth_time: datetime | None = None,
    body: dict[str, object] | None = None,
) -> Response:
    headers = await auth_headers(client, role, email=email, auth_time=auth_time)
    return await client.post(
        reject_path(incident_id), json=GOOD_REASON if body is None else body, headers=headers
    )


async def work_items(
    session_factory: async_sessionmaker[AsyncSession], incident_id: str
) -> list[SdlcWorkItem]:
    async with session_factory() as session:
        rows = await session.scalars(
            select(SdlcWorkItem)
            .where(SdlcWorkItem.incident_id == uuid.UUID(incident_id))
            .order_by(SdlcWorkItem.created_at)
        )
        return list(rows)


async def blocks(
    session_factory: async_sessionmaker[AsyncSession], event_type: str
) -> list[AuditBlock]:
    async with session_factory() as session:
        rows = await session.scalars(
            select(AuditBlock)
            .where(AuditBlock.event_type == event_type)
            .order_by(AuditBlock.sequence_number)
        )
        return list(rows)


async def timeline(
    session_factory: async_sessionmaker[AsyncSession], incident_id: str
) -> list[IncidentEvent]:
    async with session_factory() as session:
        rows = await session.scalars(
            select(IncidentEvent)
            .where(IncidentEvent.incident_id == uuid.UUID(incident_id))
            .order_by(IncidentEvent.seq)
        )
        return list(rows)


async def nothing_recorded(
    session_factory: async_sessionmaker[AsyncSession], incident_id: str
) -> None:
    """Neither a work item, nor a CODE_FIX ledger block, nor a CODE_FIX timeline entry."""
    assert await work_items(session_factory, incident_id) == []
    async with session_factory() as session:
        count = await session.scalar(
            select(func.count())
            .select_from(AuditBlock)
            .where(AuditBlock.event_type.like("CODE_FIX_%"))
        )
    assert count == 0
    assert not [
        e for e in await timeline(session_factory, incident_id) if e.type.startswith("CODE_FIX")
    ]


def segment(token: str, index: int) -> dict[str, object]:
    part = token.split(".")[index]
    loaded = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    assert isinstance(loaded, dict)
    return loaded


# --- acceptance 1: a different, recently signed-in person approves ---


async def test_approval_writes_the_ledger_block_the_row_and_sends_a_request_the_service_accepts(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    service = code_fix_wiring
    incident_id = await awaiting_code_fix(session_factory)

    response = await approve(db_client, incident_id)

    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert response.json()["success"] is True
    assert data["incident_id"] == incident_id
    assert data["status"] == "RECEIVED" and data["work_item_id"]
    assert data["repository"] == f"{OWNER}/{REPO_NAME}" and data["base_branch"] == BASE
    assert data["approval"]["approver"] == APPROVER
    assert data["approval"]["requester"] == PLANNER
    assert data["approval"]["reason"] == GOOD_REASON["reason"]

    # The row.
    (item,) = await work_items(session_factory, incident_id)
    assert str(item.approval_id) == data["approval"]["approval_id"]
    assert item.approver == APPROVER and item.requester == PLANNER
    assert item.work_item_id == data["work_item_id"]
    assert item.attempts == 1 and item.last_error is None and item.next_attempt_at is None

    # The ledger block, with who, the incident, plan and diagnosis ids, repository, acceptance.
    (block,) = await blocks(session_factory, "CODE_FIX_APPROVED")
    assert (block.actor, block.actor_type) == (APPROVER, "user")
    assert (block.target_type, block.target_id) == ("incident", incident_id)
    assert block.reason == GOOD_REASON["reason"]
    assert block.payload["approval_id"] == str(item.approval_id)
    assert block.payload["approver"] == APPROVER
    assert block.payload["repository"] == f"{OWNER}/{REPO_NAME}"
    assert block.payload["plan_id"] == item.request["plan_id"]
    assert block.payload["code_change"] == CODE_CHANGE
    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
    assert incident is not None and block.payload["incident_key"] == incident.incident_key
    assert item.request["diagnosis_id"]

    # The timeline: approved, then sent.
    kinds = [e.type for e in await timeline(session_factory, incident_id)]
    assert kinds.index("CODE_FIX_APPROVED") < kinds.index("CODE_FIX_SUBMITTED")
    assert (await blocks(session_factory, "CODE_FIX_SUBMITTED"))[0].payload["work_item_id"]

    # The request the service got, verified by the service's own verifier (the fake checks it).
    (seen,) = service.posts()
    assert seen.auth_error is None and seen.claims is not None
    assert seen.claims.iss == settings.sdlc_client_id
    assert seen.claims.aud == settings.sdlc_service_id
    token = seen.headers["authorization"].removeprefix("Bearer ")
    assert segment(token, 0) == {"alg": "EdDSA", "typ": "JWT", "kid": service.signer.key_id}
    claims = segment(token, 1)
    assert claims["bh"] == body_hash(seen.body)
    assert 0 < int(str(claims["exp"])) - int(str(claims["iat"])) <= 60
    assert seen.headers["idempotency-key"] == item.idempotency_key
    assert item.idempotency_key.endswith(str(item.approval_id))
    assert seen.headers["content-type"] == "application/json"
    assert seen.json == item.request
    assert set(seen.json) == {
        "incident_id",
        "diagnosis_id",
        "plan_id",
        "approval_id",
        "approver",
        "requester",
        "repository",
        "base_branch",
        "environment",
        "acceptance_check",
    }
    assert seen.json["incident_id"] == incident_id
    assert seen.json["approval_id"] == str(item.approval_id)
    assert seen.json["approver"] == APPROVER and seen.json["requester"] == PLANNER
    assert seen.json["repository"] == {"host": "github", "owner": OWNER, "name": REPO_NAME}
    assert seen.json["base_branch"] == BASE
    assert CODE_CHANGE in str(seen.json["acceptance_check"])


async def test_the_requester_is_the_person_who_raised_the_incident_when_nobody_asked_for_a_plan(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory, requested_by=None)

    response = await approve(db_client, incident_id)

    assert response.status_code == 202, response.text
    assert response.json()["data"]["approval"]["requester"] == RAISER
    assert code_fix_wiring.posts()[0].json["requester"] == RAISER


@pytest.mark.parametrize("role", ["Admin", "Operator", "OnCall", "SecOps", "CodeOwner"])
async def test_every_approver_role_may_approve(
    role: str,
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)

    response = await approve(db_client, incident_id, role=role)

    assert response.status_code == 202, response.text


async def test_a_signed_in_person_without_an_approver_role_is_refused(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)

    response = await approve(db_client, incident_id, role="Viewer")

    assert response.status_code == 403 and code_of(response) == "INSUFFICIENT_PERMISSIONS"
    await nothing_recorded(session_factory, incident_id)
    assert code_fix_wiring.requests == []


async def test_nobody_signed_in_is_refused(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)

    response = await db_client.post(approve_path(incident_id), json=GOOD_REASON)

    assert response.status_code == 401
    await nothing_recorded(session_factory, incident_id)


# --- acceptance 2: four-eyes and a recent sign-in ---


@pytest.mark.parametrize(
    ("email", "why"),
    [
        (PLANNER, "caused"),  # asked for the plan
        (RAISER, "raised"),  # raised the incident
        (PLANNER.upper(), "caused"),  # an address is the same person in any case
    ],
)
async def test_whoever_caused_the_proposal_or_raised_the_incident_cannot_approve(
    email: str,
    why: str,
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)

    response = await approve(db_client, incident_id, email=email)

    assert response.status_code == 403 and code_of(response) == "SELF_APPROVAL"
    assert why in response.json()["error"]["message"]
    await nothing_recorded(session_factory, incident_id)
    assert code_fix_wiring.requests == []
    # The refusal is itself written to the ledger.
    denied = await blocks(session_factory, "AUTH_ACCESS_DENIED")
    assert [b.payload["code"] for b in denied] == ["SELF_APPROVAL"]


async def test_a_sign_in_older_than_the_step_up_window_is_refused(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    stale = datetime.now(UTC) - timedelta(minutes=settings.step_up_minutes + 1)

    response = await approve(db_client, incident_id, auth_time=stale)

    assert response.status_code == 401 and code_of(response) == "STEP_UP_REQUIRED"
    await nothing_recorded(session_factory, incident_id)
    assert code_fix_wiring.requests == []


async def test_a_sign_in_just_inside_the_window_is_accepted(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    recent = datetime.now(UTC) - timedelta(minutes=settings.step_up_minutes - 1)

    response = await approve(db_client, incident_id, auth_time=recent)

    assert response.status_code == 202, response.text


# --- acceptance 3: a service that is down ---


async def test_when_the_service_is_down_the_approval_stands_and_the_send_is_retried_once(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    service = code_fix_wiring
    service.down(1)
    incident_id = await awaiting_code_fix(session_factory)

    response = await approve(db_client, incident_id)

    # Accepted, shown as "sending", with the reason it has not gone yet (no address, no token).
    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["status"] == SUBMITTING and data["work_item_id"] is None
    assert data["attempts"] == 1 and data["next_attempt_at"] is not None
    assert data["last_error"].startswith("sdlc_unavailable")
    assert "sdlc.test" not in data["last_error"] and "Bearer" not in data["last_error"]
    assert len(await blocks(session_factory, "CODE_FIX_APPROVED")) == 1
    assert await blocks(session_factory, "CODE_FIX_SUBMITTED") == []
    (item,) = await work_items(session_factory, incident_id)
    assert item.status == SUBMITTING
    assert service.stored == {}

    submitter = Submitter(session_factory, make_client(service))
    # Not yet due: nothing is sent.
    early = await submitter.sweep(now=datetime.now(UTC) + timedelta(seconds=5))
    assert early == {"submitted": 0, "retry": 0, "failed": 0, "skipped": 0}
    assert len(service.posts()) == 1
    # Due: sent, and the work item is stored once.
    later = await submitter.sweep(now=datetime.now(UTC) + timedelta(seconds=40))
    assert later["submitted"] == 1
    assert len(service.stored) == 1
    (item,) = await work_items(session_factory, incident_id)
    assert item.status == "RECEIVED" and item.work_item_id and item.last_error is None
    assert item.next_attempt_at is None

    # The retry is the same request: same key, same bytes; a new token each time.
    first, second = service.posts()
    assert first.headers["idempotency-key"] == second.headers["idempotency-key"]
    assert first.body == second.body
    assert first.headers["authorization"] != second.headers["authorization"]
    assert second.claims is not None and second.auth_error is None

    # Nothing more is sent once it is sent, and there is still one ledger block per fact.
    again = await submitter.sweep(now=datetime.now(UTC) + timedelta(hours=1))
    assert again["submitted"] == 0 and len(service.posts()) == 2
    assert len(await blocks(session_factory, "CODE_FIX_APPROVED")) == 1
    assert len(await blocks(session_factory, "CODE_FIX_SUBMITTED")) == 1


async def test_a_lost_answer_does_not_create_a_second_work_item(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    service = code_fix_wiring
    service.lose_answers = 1  # the service stores it; the answer never arrives
    incident_id = await awaiting_code_fix(session_factory)

    response = await approve(db_client, incident_id)

    assert response.json()["data"]["status"] == SUBMITTING
    assert len(service.stored) == 1
    submitter = Submitter(session_factory, make_client(service))
    assert (await submitter.sweep(now=datetime.now(UTC) + timedelta(minutes=2)))["submitted"] == 1
    assert len(service.stored) == 1  # the same item, answered 200
    (item,) = await work_items(session_factory, incident_id)
    assert item.status == "RECEIVED"
    assert item.work_item_id == next(iter(service.stored.values()))[1]
    submitted = await blocks(session_factory, "CODE_FIX_SUBMITTED")
    assert submitted[0].payload["already_stored"] is True


async def test_a_service_that_stays_down_ends_as_send_failed_and_a_person_can_approve_again(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    service = code_fix_wiring
    service.down(settings.sdlc_submit_max_attempts)
    incident_id = await awaiting_code_fix(session_factory)
    await approve(db_client, incident_id)
    submitter = Submitter(session_factory, make_client(service))
    moment = datetime.now(UTC)
    for _ in range(settings.sdlc_submit_max_attempts - 1):
        moment += timedelta(hours=1)
        await submitter.sweep(now=moment)

    (item,) = await work_items(session_factory, incident_id)
    assert item.status == SUBMIT_FAILED and item.attempts == settings.sdlc_submit_max_attempts
    assert item.next_attempt_at is None
    ended = await blocks(session_factory, "CODE_FIX_SUBMIT_FAILED")
    assert len(ended) == 1 and ended[0].payload["retryable"] is True

    # The failed one no longer blocks: a new approval, with its own id and key, goes through.
    response = await approve(db_client, incident_id, email=OTHER_APPROVER)
    assert response.status_code == 202, response.text
    assert response.json()["data"]["status"] == "RECEIVED"
    items = await work_items(session_factory, incident_id)
    assert len(items) == 2
    assert items[0].approval_id != items[1].approval_id
    assert items[0].idempotency_key != items[1].idempotency_key
    assert len(service.stored) == 1


async def test_a_refusal_that_retrying_cannot_change_ends_at_once(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    service = code_fix_wiring
    service.answer(401, {"success": False, "data": None, "error": {"code": "bad_signature"}})
    incident_id = await awaiting_code_fix(session_factory)

    response = await approve(db_client, incident_id)

    assert response.status_code == 202
    assert response.json()["data"]["status"] == SUBMIT_FAILED
    assert response.json()["data"]["last_error"].startswith("bad_signature")
    assert len(await blocks(session_factory, "CODE_FIX_APPROVED")) == 1
    assert len(await blocks(session_factory, "CODE_FIX_SUBMIT_FAILED")) == 1
    assert len(service.posts()) == 1


async def test_a_service_that_is_not_set_up_refuses_before_anything_is_written(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "sdlc_service_url", "")
    incident_id = await awaiting_code_fix(session_factory)

    response = await approve(db_client, incident_id)

    assert response.status_code == 409 and code_of(response) == "SDLC_NOT_CONFIGURED"
    await nothing_recorded(session_factory, incident_id)


# --- acceptance 4: one open work item; the repository ---


async def test_approving_again_while_one_is_open_is_a_conflict(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    service = code_fix_wiring
    incident_id = await awaiting_code_fix(session_factory)
    assert (await approve(db_client, incident_id)).status_code == 202

    again = await approve(db_client, incident_id, email=OTHER_APPROVER)

    assert again.status_code == 409 and code_of(again) == "CODE_FIX_IN_PROGRESS"
    assert again.json()["error"]["details"] == {"state": "RECEIVED"}
    assert len(await work_items(session_factory, incident_id)) == 1
    assert len(await blocks(session_factory, "CODE_FIX_APPROVED")) == 1
    assert len(service.posts()) == 1


async def test_approving_again_while_the_first_is_still_being_sent_is_a_conflict(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    code_fix_wiring.down(1)
    incident_id = await awaiting_code_fix(session_factory)
    assert (await approve(db_client, incident_id)).json()["data"]["status"] == SUBMITTING

    again = await approve(db_client, incident_id, email=OTHER_APPROVER)

    assert again.status_code == 409 and code_of(again) == "CODE_FIX_IN_PROGRESS"
    assert again.json()["error"]["details"] == {"state": SUBMITTING}
    assert len(await work_items(session_factory, incident_id)) == 1


async def test_rejecting_while_a_code_fix_is_open_is_a_conflict_too(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    assert (await approve(db_client, incident_id)).status_code == 202

    response = await reject(db_client, incident_id, email=OTHER_APPROVER)

    assert response.status_code == 409 and code_of(response) == "CODE_FIX_IN_PROGRESS"
    assert await blocks(session_factory, "CODE_FIX_REJECTED") == []


async def test_two_approvals_at_the_same_moment_make_one_work_item(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)

    first, second = await asyncio.gather(
        approve(db_client, incident_id, email=APPROVER),
        approve(db_client, incident_id, email=OTHER_APPROVER),
    )

    assert sorted([first.status_code, second.status_code]) == [202, 409]
    assert len(await work_items(session_factory, incident_id)) == 1
    assert len(await blocks(session_factory, "CODE_FIX_APPROVED")) == 1
    assert len(code_fix_wiring.stored) == 1


async def test_a_product_without_a_repository_cannot_be_approved(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "sdlc_repositories", {})
    incident_id = await awaiting_code_fix(session_factory)

    response = await approve(db_client, incident_id)

    # API-v2.md says 409 `NO_REPOSITORY`; the story's acceptance 4 says 422 (see the report).
    assert response.status_code == 409 and code_of(response) == "NO_REPOSITORY"
    assert "RITESYNC" in response.json()["error"]["message"]
    await nothing_recorded(session_factory, incident_id)
    assert code_fix_wiring.requests == []


async def test_a_repository_connected_to_another_product_is_not_used(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import SdlcRepository

    monkeypatch.setattr(
        settings, "sdlc_repositories", {"OTHERPRODUCT": SdlcRepository(owner="x", name="y")}
    )
    incident_id = await awaiting_code_fix(session_factory)

    response = await approve(db_client, incident_id)

    assert code_of(response) == "NO_REPOSITORY"
    await nothing_recorded(session_factory, incident_id)


async def test_the_repository_is_found_whatever_the_case_of_the_product_key(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import SdlcRepository

    monkeypatch.setattr(
        settings,
        "sdlc_repositories",
        {"ritesync": SdlcRepository(owner="Acme", name="loader", base_branch="release/1")},
    )
    incident_id = await awaiting_code_fix(session_factory)

    response = await approve(db_client, incident_id)

    assert response.status_code == 202, response.text
    assert response.json()["data"]["repository"] == "Acme/loader"
    assert code_fix_wiring.posts()[0].json["base_branch"] == "release/1"


# --- the incident must be waiting for a code fix ---


@pytest.mark.parametrize("status", ["OPEN", "INVESTIGATING", "AWAITING_APPROVAL", "RESOLVED"])
async def test_an_incident_not_waiting_for_a_code_fix_is_a_conflict(
    status: str,
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory, status=status)

    for call in (approve, reject):
        response = await call(db_client, incident_id)
        assert response.status_code == 409 and code_of(response) == "NOT_AWAITING_CODE_FIX"
        assert response.json()["error"]["details"] == {"state": status}
    await nothing_recorded(session_factory, incident_id)
    assert code_fix_wiring.requests == []


async def test_a_later_plan_that_needs_no_code_change_means_nothing_to_approve(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory, kind="no_plan")

    response = await approve(db_client, incident_id)

    assert response.status_code == 409 and code_of(response) == "NOT_AWAITING_CODE_FIX"


async def test_an_unknown_incident_is_not_found(
    db_client: AsyncClient, code_fix_wiring: FakeSdlcService
) -> None:
    for call in (approve, reject):
        response = await call(db_client, str(uuid.uuid4()))
        assert response.status_code == 404 and code_of(response) == "INCIDENT_NOT_FOUND"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"reason": "no"},
        {"reason": "   "},
        {"reason": "x" * 501},
        {"reason": "A fine reason", "repository": "evil/repo"},
    ],
)
async def test_a_bad_body_is_a_validation_error(
    body: dict[str, object],
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)

    for call in (approve, reject):
        response = await call(db_client, incident_id, body=body)
        assert response.status_code == 422
    await nothing_recorded(session_factory, incident_id)


async def test_a_bad_incident_id_is_a_validation_error(
    db_client: AsyncClient, code_fix_wiring: FakeSdlcService
) -> None:
    response = await approve(db_client, "not-a-uuid")

    assert response.status_code == 422


# --- the ledger block and the row are one transaction ---


async def test_when_the_ledger_cannot_be_written_no_work_item_is_left_behind(
    session_factory: async_sessionmaker[AsyncSession],
    sdlc_settings: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)

    async def broken(self: AuditRepository, *args: object, **kwargs: object) -> None:
        raise RuntimeError("ledger down")

    monkeypatch.setattr(AuditRepository, "append_block", broken)
    user = CurrentUser(
        email=APPROVER, name="Approver", roles=["Operator"], auth_time=datetime.now(UTC)
    )
    async with session_factory() as session:
        with pytest.raises(RuntimeError):
            await CodeFixApprovalService(session).approve(
                uuid.UUID(incident_id), user=user, reason="Looks right", path="/x"
            )
    monkeypatch.undo()

    await nothing_recorded(session_factory, incident_id)


# --- rejecting ---


async def test_rejecting_writes_the_ledger_block_and_the_timeline_and_sends_nothing(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)

    response = await reject(db_client, incident_id, body={"reason": "Not worth a code change"})

    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"incident_id": incident_id, "status": "rejected"}
    (block,) = await blocks(session_factory, "CODE_FIX_REJECTED")
    assert (block.actor, block.actor_type) == (APPROVER, "user")
    assert (block.target_type, block.target_id) == ("incident", incident_id)
    assert block.reason == "Not worth a code change"
    assert block.payload["approver"] == APPROVER and block.payload["requester"] == PLANNER
    entry = [
        e for e in await timeline(session_factory, incident_id) if e.type == "CODE_FIX_REJECTED"
    ]
    assert len(entry) == 1 and entry[0].actor == APPROVER
    # No work item, no call, and the incident stays open for people.
    assert await work_items(session_factory, incident_id) == []
    assert code_fix_wiring.requests == []
    assert await blocks(session_factory, "CODE_FIX_APPROVED") == []
    async with session_factory() as session:
        incident = await session.get(Incident, uuid.UUID(incident_id))
    assert incident is not None and incident.status == "AWAITING_CODE_FIX"


@pytest.mark.parametrize("email", [PLANNER, RAISER])
async def test_whoever_caused_the_proposal_cannot_reject_it_either(
    email: str,
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)

    response = await reject(db_client, incident_id, email=email)

    assert response.status_code == 403 and code_of(response) == "SELF_APPROVAL"
    await nothing_recorded(session_factory, incident_id)


async def test_rejecting_needs_a_recent_sign_in_and_an_approver_role(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    code_fix_wiring: FakeSdlcService,
) -> None:
    incident_id = await awaiting_code_fix(session_factory)
    stale = datetime.now(UTC) - timedelta(minutes=settings.step_up_minutes + 1)

    old = await reject(db_client, incident_id, auth_time=stale)
    viewer = await reject(db_client, incident_id, role="Viewer")
    anonymous = await db_client.post(reject_path(incident_id), json=GOOD_REASON)

    assert (old.status_code, code_of(old)) == (401, "STEP_UP_REQUIRED")
    assert (viewer.status_code, code_of(viewer)) == (403, "INSUFFICIENT_PERMISSIONS")
    assert anonymous.status_code == 401
    await nothing_recorded(session_factory, incident_id)
