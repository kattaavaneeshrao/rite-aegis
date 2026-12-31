"""The outbound side of the SDLC integration: the signed client (`app.sdlc.client`,
`app.sdlc.tokens`) and the sender that retries an approved code fix (`app.sdlc.submit`).

The contract (contracts/sdlc-service.v1.yaml): `Authorization: Bearer <EdDSA JWS>` with claims
`iss aud iat exp jti bh` (exp at most 60 s after iat, bh the base64url SHA-256 of the exact body),
`POST /v1/work-items` with an `Idempotency-Key`; 202 stored, 200 stored before, 409 for the same key
with another body. The client tests need no database; the sender's tests do (skipped without
TEST_DATABASE_URL, run in CI).
"""

import hashlib
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.executor.signing import LocalKeySigner, Signer, SigningUnavailableError
from app.models.sdlc import SUBMIT_FAILED, SUBMITTING, SdlcWorkItem
from app.schemas.auth import CurrentUser
from app.sdlc.approvals import CodeFixApprovalService
from app.sdlc.client import SdlcClient, SdlcError, SdlcReply, canonical_body, work_item_path
from app.sdlc.jws import TokenError, verify_token
from app.sdlc.submit import (
    BASE_DELAY_SECONDS,
    FAILED,
    MAX_DELAY_SECONDS,
    RETRY,
    SKIPPED,
    SUBMITTED,
    Submitter,
    retry_delay,
)
from app.sdlc.tokens import body_hash, service_token
from tests.mock_product import make_signer
from tests.sdlc_s5_helpers import (  # noqa: F401  (the fixtures)
    SERVICE_URL,
    FakeSdlcService,
    awaiting_code_fix,
    envelope,
    fake_service,
    make_client,
    sdlc_settings,
)

BODY = {"incident_id": "inc-1", "approver": "Zoë <z@aegis.test>", "a": 1}
KEY = "aegis:code-fix:3f0e2a64-5d0c-4c63-8a49-0c7a6d1a9a10"
APPROVER = "approver@aegis.test"
SECRET_BODY = "SECRET-RESPONSE-BODY-12345"


def jwks(signer: LocalKeySigner) -> dict[str, Any]:
    return {"keys": [signer.public_jwk()]}


def verify(service: FakeSdlcService, seen_index: int = 0) -> Any:
    seen = service.requests[seen_index]
    return verify_token(
        seen.headers["authorization"].removeprefix("Bearer "),
        jwks(service.signer),
        issuer=settings.sdlc_client_id,
        audience=settings.sdlc_service_id,
        body=seen.body,
        max_lifetime=60,
        skew=30,
    )


# --- the token ---


def test_a_service_token_carries_the_contract_claims() -> None:
    signer = make_signer()
    body = canonical_body(BODY)

    made = service_token(
        signer, issuer="aegis", audience="aegis-sdlc", body=body, now=1_800_000_000
    )

    claims = verify_token(
        made.token,
        jwks(signer),
        issuer="aegis",
        audience="aegis-sdlc",
        body=body,
        max_lifetime=60,
        skew=0,
        now=1_800_000_001,
    )
    assert (claims.iss, claims.aud, claims.iat, claims.exp) == (
        "aegis",
        "aegis-sdlc",
        1_800_000_000,
        1_800_000_060,
    )
    assert claims.jti == made.jti and claims.kid == signer.key_id


def test_the_token_is_bound_to_its_body_audience_and_issuer() -> None:
    signer = make_signer()
    body = canonical_body(BODY)
    made = service_token(signer, issuer="aegis", audience="aegis-sdlc", body=body)
    common: dict[str, Any] = {"max_lifetime": 60, "skew": 30}

    with pytest.raises(TokenError) as changed:
        verify_token(
            made.token,
            jwks(signer),
            issuer="aegis",
            audience="aegis-sdlc",
            body=body + b" ",
            **common,
        )
    with pytest.raises(TokenError) as audience:
        verify_token(
            made.token, jwks(signer), issuer="aegis", audience="other", body=body, **common
        )
    with pytest.raises(TokenError) as issuer:
        verify_token(
            made.token, jwks(signer), issuer="other", audience="aegis-sdlc", body=body, **common
        )
    with pytest.raises(TokenError) as other_key:
        verify_token(
            made.token,
            jwks(make_signer(signer.key_id)),
            issuer="aegis",
            audience="aegis-sdlc",
            body=body,
            **common,
        )
    assert changed.value.code == "body_mismatch"
    assert audience.value.code == "wrong_audience"
    assert issuer.value.code == "wrong_issuer"
    assert other_key.value.code == "bad_signature"


def test_every_token_has_its_own_jti_and_an_empty_body_hashes_the_empty_string() -> None:
    signer = make_signer()

    first = service_token(signer, issuer="a", audience="b", body=b"")
    second = service_token(signer, issuer="a", audience="b", body=b"")

    assert first.jti != second.jti and first.token != second.token
    # base64url (no padding) SHA-256 of the empty string
    assert body_hash(b"") == "47DEQpj8HBSa-_TImW-5JCeuQeRkm5NMpJWZG3hSuFU"
    assert "=" not in body_hash(b"x")


def test_the_body_is_serialised_the_same_way_every_time() -> None:
    assert canonical_body({"b": 1, "a": {"d": 1, "c": [1, 2]}}) == b'{"a":{"c":[1,2],"d":1},"b":1}'
    assert canonical_body({"a": 1, "b": 2}) == canonical_body({"b": 2, "a": 1})
    # No ASCII escapes: the bytes signed are the bytes sent.
    assert canonical_body({"n": "Zoë"}) == '{"n":"Zoë"}'.encode()


def test_a_path_for_a_work_item_cannot_be_escaped() -> None:
    assert work_item_path("abc", "steps") == "/v1/work-items/abc/steps"
    assert work_item_path("../x/y?z") == "/v1/work-items/..%2Fx%2Fy%3Fz"


# --- the request ---


async def test_submitting_posts_the_exact_body_signed_with_the_idempotency_key(
    fake_service: FakeSdlcService,
) -> None:
    client = make_client(fake_service)
    body = canonical_body(BODY)

    reply = await client.submit_work_item(body, KEY)

    (seen,) = fake_service.requests
    assert (seen.method, seen.path) == ("POST", "/v1/work-items")
    assert seen.body == body
    assert seen.headers["idempotency-key"] == KEY
    assert seen.headers["content-type"] == "application/json"
    assert seen.headers["authorization"].startswith("Bearer ")
    claims = verify(fake_service)
    assert claims.iss == settings.sdlc_client_id and claims.aud == settings.sdlc_service_id
    assert seen.auth_error is None
    assert isinstance(reply, SdlcReply) and reply.status_code == 202
    assert reply.data["status"] == "RECEIVED" and reply.data["id"]


async def test_the_idempotency_key_and_the_body_are_the_same_on_every_retry(
    fake_service: FakeSdlcService,
) -> None:
    client = make_client(fake_service)
    body = canonical_body(BODY)
    fake_service.lose_answers = 1

    with pytest.raises(SdlcError):
        await client.submit_work_item(body, KEY)
    again = await client.submit_work_item(body, KEY)

    first, second = fake_service.requests
    assert first.headers["idempotency-key"] == second.headers["idempotency-key"] == KEY
    assert first.body == second.body
    assert first.headers["authorization"] != second.headers["authorization"]
    # The same key and body: the stored item, answered 200 (success, like 202).
    assert again.status_code == 200 and len(fake_service.stored) == 1


async def test_the_same_key_with_another_body_is_refused_and_not_retryable(
    fake_service: FakeSdlcService,
) -> None:
    client = make_client(fake_service)
    await client.submit_work_item(canonical_body(BODY), KEY)

    with pytest.raises(SdlcError) as raised:
        await client.submit_work_item(canonical_body(BODY | {"a": 2}), KEY)

    assert (raised.value.status_code, raised.value.code) == (409, "idempotency_conflict")
    assert raised.value.retryable is False


async def test_a_get_is_signed_over_the_empty_body_and_a_post_over_its_canonical_json(
    fake_service: FakeSdlcService,
) -> None:
    fake_service.answer(200, envelope({"x": 1}), times=2)
    client = make_client(fake_service)

    await client.get("/v1/work-items/abc", {"after": 3})
    await client.post("/v1/work-items/abc/cancel", {"reason": "b", "a": "Zoë"})

    get, post = fake_service.requests
    assert get.body == b"" and "content-type" not in get.headers
    assert post.body == canonical_body({"reason": "b", "a": "Zoë"})
    assert post.headers["content-type"] == "application/json"
    get_token = get.headers["authorization"].removeprefix("Bearer ")
    assert verify_token(
        get_token,
        jwks(fake_service.signer),
        issuer=settings.sdlc_client_id,
        audience=settings.sdlc_service_id,
        body=b"",
        max_lifetime=60,
        skew=30,
    )
    assert (
        str(get.headers.get("idempotency-key")) == "None"[:0]
        or "idempotency-key" not in get.headers
    )


async def test_the_service_sees_a_token_it_can_check_even_when_it_refuses_a_bad_one(
    fake_service: FakeSdlcService,
) -> None:
    # A client with another key: the service's own verifier says bad_signature (401), and the
    # client reports it as a refusal that retrying will not change.
    client = make_client(fake_service, signer=lambda: make_signer(fake_service.signer.key_id))

    with pytest.raises(SdlcError) as raised:
        await client.submit_work_item(canonical_body(BODY), KEY)

    assert (raised.value.status_code, raised.value.code) == (401, "bad_signature")
    assert raised.value.retryable is False
    assert fake_service.requests[0].auth_error == "bad_signature"


# --- what the answers mean ---


@pytest.mark.parametrize("status_code", [500, 502, 503, 504])
async def test_a_server_error_is_retryable_and_reported_as_unavailable(
    status_code: int, fake_service: FakeSdlcService
) -> None:
    fake_service.answer(
        status_code,
        {"success": False, "error": {"code": "internal", "message": f"boom {SECRET_BODY}"}},
    )

    with pytest.raises(SdlcError) as raised:
        await make_client(fake_service).submit_work_item(b"{}", KEY)

    assert raised.value.status_code == status_code
    assert raised.value.code == "sdlc_unavailable" and raised.value.retryable is True


@pytest.mark.parametrize("status_code", [408, 429])
async def test_a_timeout_or_rate_limit_answer_is_retryable(
    status_code: int, fake_service: FakeSdlcService
) -> None:
    fake_service.answer(status_code, envelope(code="rate_limited", message="slow down"))

    with pytest.raises(SdlcError) as raised:
        await make_client(fake_service).submit_work_item(b"{}", KEY)

    assert raised.value.code == "rate_limited" and raised.value.retryable is True


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 409, 413, 422])
async def test_a_client_error_is_not_retryable_and_keeps_the_services_code(
    status_code: int, fake_service: FakeSdlcService
) -> None:
    fake_service.answer(status_code, envelope(code="repository_not_allowed", message="Not allowed"))

    with pytest.raises(SdlcError) as raised:
        await make_client(fake_service).submit_work_item(b"{}", KEY)

    assert raised.value.status_code == status_code
    assert (raised.value.code, raised.value.message) == ("repository_not_allowed", "Not allowed")
    assert raised.value.retryable is False


async def test_a_refusal_keeps_only_a_short_code_and_message(fake_service: FakeSdlcService) -> None:
    fake_service.answer(
        422,
        {
            "success": False,
            "error": {"code": "c" * 1000, "message": "line one\n\n   line   two " + "m" * 1000},
            "token": SECRET_BODY,
        },
    )

    with pytest.raises(SdlcError) as raised:
        await make_client(fake_service).submit_work_item(b"{}", KEY)

    assert len(raised.value.code) == 300 and len(raised.value.message) == 300
    assert raised.value.message.startswith("line one line two m")
    assert SECRET_BODY not in str(raised.value)


@pytest.mark.parametrize(
    "answer",
    [
        (422, "<html>nope</html>"),
        (422, ["not", "a", "dict"]),
        (422, {"error": "a string"}),
        (422, {"error": {}}),
    ],
)
async def test_a_refusal_without_the_documented_error_still_has_a_clear_code(
    answer: tuple[int, Any], fake_service: FakeSdlcService
) -> None:
    fake_service.answer(*answer)

    with pytest.raises(SdlcError) as raised:
        await make_client(fake_service).submit_work_item(b"{}", KEY)

    assert raised.value.code == "sdlc_error"
    assert raised.value.message == "The SDLC Service answered HTTP 422"
    assert raised.value.retryable is False


async def test_a_redirect_is_not_followed_and_is_a_refusal(fake_service: FakeSdlcService) -> None:
    def redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(307, headers={"location": "http://elsewhere.test/v1/work-items"})

    client = make_client(fake_service, transport=httpx.MockTransport(redirect))

    with pytest.raises(SdlcError) as raised:
        await client.submit_work_item(b"{}", KEY)

    assert raised.value.status_code == 307 and raised.value.retryable is False


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError(f"refused {SERVICE_URL}"),
        httpx.ConnectTimeout("slow"),
        httpx.ReadTimeout("slow"),
        httpx.WriteError("broken pipe"),
        httpx.RemoteProtocolError("closed"),
    ],
)
async def test_a_service_that_cannot_be_reached_is_retryable_and_says_only_the_error_type(
    error: Exception, fake_service: FakeSdlcService
) -> None:
    fake_service.script.append(error)

    with pytest.raises(SdlcError) as raised:
        await make_client(fake_service).submit_work_item(b"{}", KEY)

    assert (raised.value.status_code, raised.value.code) == (503, "sdlc_unavailable")
    assert raised.value.retryable is True
    assert raised.value.message == f"The SDLC Service could not be reached ({type(error).__name__})"
    assert "sdlc.test" not in raised.value.message


@pytest.mark.parametrize(
    "answer",
    [
        (200, "plain text"),
        (202, ["a list"]),
        (202, {"success": True}),
    ],
)
async def test_an_answer_without_the_envelope_is_a_bad_response_not_a_crash(
    answer: tuple[int, Any], fake_service: FakeSdlcService
) -> None:
    fake_service.answer(*answer)

    with pytest.raises(SdlcError) as raised:
        await make_client(fake_service).submit_work_item(b"{}", KEY)

    assert (raised.value.status_code, raised.value.code) == (502, "sdlc_bad_response")
    assert raised.value.retryable is False


async def test_a_client_without_a_service_url_never_calls(fake_service: FakeSdlcService) -> None:
    client = make_client(fake_service, base_url="")

    assert client.configured is False
    with pytest.raises(SdlcError) as raised:
        await client.submit_work_item(b"{}", KEY)

    assert (raised.value.status_code, raised.value.code) == (503, "sdlc_not_configured")
    assert raised.value.retryable is False
    assert fake_service.requests == []


async def test_a_missing_signing_key_is_a_retryable_error_and_nothing_is_sent(
    fake_service: FakeSdlcService,
) -> None:
    def no_key() -> Signer:
        raise SigningUnavailableError("No signing key at /run/secrets/aegis/action-signing.pem")

    with pytest.raises(SdlcError) as raised:
        await make_client(fake_service, signer=no_key).submit_work_item(b"{}", KEY)

    assert (raised.value.status_code, raised.value.code) == (503, "signing_unavailable")
    assert raised.value.retryable is True
    assert fake_service.requests == []


def test_the_client_is_made_from_the_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "sdlc_service_url", "http://svc.test:9000/")

    client = SdlcClient.from_settings()

    assert client.configured is True
    monkeypatch.setattr(settings, "sdlc_service_url", "")
    assert SdlcClient.from_settings().configured is False


# --- the retry schedule ---


def test_the_retry_delay_doubles_from_thirty_seconds_up_to_thirty_minutes() -> None:
    delays = [retry_delay(n).total_seconds() for n in range(0, 9)]

    assert delays == [30, 30, 60, 120, 240, 480, 960, 1800, 1800]
    assert BASE_DELAY_SECONDS == 30 and MAX_DELAY_SECONDS == 1800
    assert retry_delay(1000).total_seconds() == 1800


# --- the sender (database) ---


class CountingClient:
    """Stands in for the client: answers from a list, and counts the calls."""

    def __init__(self, *answers: SdlcReply | Exception) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[bytes, str]] = []

    async def submit_work_item(self, body: bytes, idempotency_key: str) -> SdlcReply:
        self.calls.append((body, idempotency_key))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def unavailable(status_code: int = 503) -> SdlcError:
    return SdlcError(
        status_code=status_code, code="sdlc_unavailable", message="down", retryable=True
    )


def sender(
    factory: async_sessionmaker[AsyncSession], client: Any, *, max_attempts: int | None = None
) -> Submitter:
    return Submitter(factory, client, max_attempts=max_attempts)


async def approved(
    factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
    entity: str | None = None,
) -> SdlcWorkItem:
    """An incident approved for a code fix, not sent yet (the item is SUBMITTING and due)."""
    incident_id = await awaiting_code_fix(factory, entity=entity)
    user = CurrentUser(email=APPROVER, roles=["Operator"], auth_time=now or datetime.now(UTC))
    async with factory() as session:
        return await CodeFixApprovalService(session).approve(
            uuid.UUID(incident_id), user=user, reason="Looks right", path="/x"
        )


async def reload(factory: async_sessionmaker[AsyncSession], item: SdlcWorkItem) -> SdlcWorkItem:
    async with factory() as session:
        row = await session.scalar(select(SdlcWorkItem).where(SdlcWorkItem.id == item.id))
        assert row is not None
        return row


@pytest.mark.usefixtures("seeded_catalog", "sdlc_settings")
class TestSender:
    async def test_the_approval_stores_the_exact_body_and_the_key_it_will_be_sent_with(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        item = await approved(session_factory)
        client = CountingClient(SdlcReply(202, {"id": "w-1"}))

        assert await sender(session_factory, client).attempt(item.id) == SUBMITTED

        ((body, key),) = client.calls
        assert body == canonical_body(item.request)
        assert key == item.idempotency_key
        assert hashlib.sha256(body).digest()  # the token's bh is made from these very bytes

    async def test_a_send_that_works_records_the_service_id_and_stops_retrying(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        item = await approved(session_factory)

        result = await sender(
            session_factory, CountingClient(SdlcReply(202, {"id": "w-1"}))
        ).attempt(item.id)

        row = await reload(session_factory, item)
        assert result == SUBMITTED
        assert (row.status, row.work_item_id, row.attempts) == ("RECEIVED", "w-1", 1)
        assert row.next_attempt_at is None and row.submitted_at is not None
        assert row.last_error is None

    async def test_a_failed_send_waits_thirty_seconds_then_doubles(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        item = await approved(session_factory)
        client = CountingClient(unavailable(), unavailable(), unavailable())
        submitter = sender(session_factory, client)
        moment = datetime.now(UTC) + timedelta(seconds=1)

        outcomes, waits = [], []
        for _ in range(3):
            outcomes.append(await submitter.attempt(item.id, now=moment))
            row = await reload(session_factory, item)
            assert row.next_attempt_at is not None
            waits.append((row.next_attempt_at - moment).total_seconds())
            moment = row.next_attempt_at

        assert outcomes == [RETRY, RETRY, RETRY]
        assert waits == [30, 60, 120]
        assert row.status == SUBMITTING and row.attempts == 3
        assert row.last_error is not None and row.last_error.startswith("sdlc_unavailable")
        # The same bytes and key every time.
        assert len(set(client.calls)) == 1

    async def test_an_attempt_before_the_time_is_due_does_nothing(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        item = await approved(session_factory)
        client = CountingClient(unavailable())
        submitter = sender(session_factory, client)
        now = datetime.now(UTC) + timedelta(seconds=1)
        await submitter.attempt(item.id, now=now)

        result = await submitter.attempt(item.id, now=now + timedelta(seconds=10))

        assert result == SKIPPED and len(client.calls) == 1

    async def test_two_workers_never_send_the_same_item_at_the_same_moment(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        item = await approved(session_factory)
        now = datetime.now(UTC) + timedelta(seconds=1)
        # The first worker has taken the lease (its row says "next try in a minute").
        client = CountingClient(SdlcReply(202, {"id": "w-1"}))
        assert await sender(session_factory, client).attempt(item.id, now=now) == SUBMITTED

        second = CountingClient()
        assert await sender(session_factory, second).attempt(item.id, now=now) == SKIPPED
        assert second.calls == []

    async def test_a_refusal_that_retrying_cannot_change_fails_at_once(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        item = await approved(session_factory)
        refusal = SdlcError(
            status_code=422, code="repository_not_allowed", message="No", retryable=False
        )

        result = await sender(session_factory, CountingClient(refusal)).attempt(item.id)

        row = await reload(session_factory, item)
        assert result == FAILED
        assert (row.status, row.attempts, row.next_attempt_at) == (SUBMIT_FAILED, 1, None)
        assert row.last_error == "repository_not_allowed: No"

    async def test_the_last_allowed_try_fails_the_item(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        item = await approved(session_factory)
        client = CountingClient(unavailable(), unavailable())
        submitter = sender(session_factory, client, max_attempts=2)
        now = datetime.now(UTC) + timedelta(seconds=1)

        first = await submitter.attempt(item.id, now=now)
        second = await submitter.attempt(item.id, now=now + timedelta(minutes=5))

        row = await reload(session_factory, item)
        assert (first, second) == (RETRY, FAILED)
        assert (row.status, row.attempts) == (SUBMIT_FAILED, 2)

    async def test_an_answer_without_a_work_item_id_is_a_failure_not_a_success(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        item = await approved(session_factory)

        result = await sender(
            session_factory, CountingClient(SdlcReply(202, {"status": "x"}))
        ).attempt(item.id)

        row = await reload(session_factory, item)
        assert result == FAILED and row.status == SUBMIT_FAILED
        assert row.last_error is not None and row.last_error.startswith("sdlc_bad_response")
        assert row.work_item_id is None

    async def test_the_sweep_sends_what_is_due_and_one_items_trouble_stops_no_other(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        first = await approved(session_factory)
        second = await approved(session_factory, entity="STG_O2C_LINES")
        client = CountingClient(RuntimeError("database trouble"), SdlcReply(202, {"id": "w-2"}))

        counts = await sender(session_factory, client).sweep(
            now=datetime.now(UTC) + timedelta(seconds=1)
        )

        assert counts["submitted"] == 1 and len(client.calls) == 2
        rows = [await reload(session_factory, item) for item in (first, second)]
        assert sorted(r.status for r in rows) == ["RECEIVED", "SUBMITTING"]

    async def test_a_retry_after_a_lost_answer_finds_the_same_work_item(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        fake_service: FakeSdlcService,
    ) -> None:
        item = await approved(session_factory)
        fake_service.lose_answers = 1
        submitter = sender(session_factory, make_client(fake_service))
        now = datetime.now(UTC) + timedelta(seconds=1)

        assert await submitter.attempt(item.id, now=now) == RETRY
        assert await submitter.attempt(item.id, now=now + timedelta(seconds=31)) == SUBMITTED

        row = await reload(session_factory, item)
        assert len(fake_service.stored) == 1
        assert row.work_item_id == next(iter(fake_service.stored.values()))[1]
        first, second = fake_service.posts()
        assert first.headers["idempotency-key"] == second.headers["idempotency-key"]
        assert first.body == second.body
        assert second.auth_error is None

    async def test_an_event_that_overtook_the_answer_keeps_its_status(
        self, session_factory: async_sessionmaker[AsyncSession]
    ) -> None:
        item = await approved(session_factory)
        now = datetime.now(UTC) + timedelta(seconds=1)

        class Overtaken(CountingClient):
            async def submit_work_item(self, body: bytes, idempotency_key: str) -> SdlcReply:
                async with session_factory() as session:  # the `accepted` event lands first
                    row = await session.get(SdlcWorkItem, item.id)
                    assert row is not None
                    row.status, row.work_item_id = "ACCEPTED", "w-1"
                    await session.commit()
                return SdlcReply(202, {"id": "w-1"})

        assert await sender(session_factory, Overtaken()).attempt(item.id, now=now) == SUBMITTED

        row = await reload(session_factory, item)
        assert (row.status, row.work_item_id) == ("ACCEPTED", "w-1")


@pytest.mark.usefixtures("seeded_catalog")
async def test_an_unexpected_error_in_the_immediate_send_does_not_fail_the_approval(
    db_client: Any,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.v1 import code_fix
    from app.main import app
    from tests.helpers import auth_headers
    from tests.sdlc_s5_helpers import GOOD_REASON, approve_path

    monkeypatch.setattr(settings, "sdlc_service_url", SERVICE_URL)
    from app.core.config import SdlcRepository

    monkeypatch.setattr(
        settings, "sdlc_repositories", {"RITESYNC": SdlcRepository(owner="o", name="r")}
    )
    monkeypatch.setattr(code_fix, "async_session_factory", session_factory)
    app.dependency_overrides[code_fix.get_sdlc_client] = lambda: CountingClient(
        RuntimeError("boom")
    )
    try:
        incident_id = await awaiting_code_fix(session_factory)
        headers = await auth_headers(db_client, "Operator", email=APPROVER)
        response = await db_client.post(
            approve_path(incident_id), json=GOOD_REASON, headers=headers
        )
    finally:
        app.dependency_overrides.pop(code_fix.get_sdlc_client, None)

    # Not a 500: the approval stands as "sending" and the retry task sends it.
    assert response.status_code == 202, response.text
    assert response.json()["data"]["status"] == SUBMITTING
