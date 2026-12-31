"""Console sign-in sessions in Redis (story 01, decision E3 revised): the cookie, CSRF, idle and
absolute expiry, fresh sign-in, sign-out, and Redis deleting ended sessions by itself.

The `browser` client keeps cookies over https, like a browser. Sessions live in a real Redis
when TEST_REDIS_URL is set (CI), otherwise in an in-memory stand-in, so these run anywhere.
"""

import asyncio
import hashlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import get_session_store
from app.main import app
from app.services.sessions import (
    BACKGROUND_HEADER,
    CSRF_HEADER,
    KEEP_ENDED,
    KEY_PREFIX,
    SESSION_COOKIE,
    SessionStore,
    csrf_matches,
    csrf_token_for,
    is_fresh,
)
from tests.conftest import RecordingAuthAuditor
from tests.helpers import auth_headers
from tests.incident_helpers import audit_count
from tests.people_helpers import PASSWORD, add_with_password

# --- Pure helpers ---


def test_csrf_tokens_belong_to_one_session() -> None:
    token = csrf_token_for("session-a")
    assert csrf_matches("session-a", token)
    assert not csrf_matches("session-b", token)
    assert not csrf_matches("session-a", None)


def test_a_sign_in_is_fresh_for_fifteen_minutes() -> None:
    now = datetime.now(UTC)
    assert is_fresh(now - timedelta(minutes=14), now=now)
    assert not is_fresh(now - timedelta(minutes=16), now=now)
    assert not is_fresh(None, now=now)


# --- Through the API, with sessions in Redis ---


async def sign_in(browser: AsyncClient, role: str = "Operator", email: str | None = None) -> str:
    """A session as a sign-in leaves it, its cookie in the browser; returns the CSRF token.
    (Signing in itself, with a password, is in test_people.py.)"""
    headers = await auth_headers(browser, role, email=email)
    raw = headers["Cookie"].split("=", 1)[1]
    browser.cookies.set(SESSION_COOKIE, raw, domain="console.test")
    return headers[CSRF_HEADER]


def stored_key(browser: AsyncClient) -> str:
    return KEY_PREFIX + hashlib.sha256(browser.cookies[SESSION_COOKIE].encode()).hexdigest()


async def set_fields(redis: Redis, key: str, **fields: datetime) -> None:
    await redis.hset(key, mapping={name: value.isoformat() for name, value in fields.items()})  # type: ignore[misc]


async def test_redis_holds_only_the_session_ids_hash_and_deletes_it_by_itself(
    browser: AsyncClient, redis_client: Redis
) -> None:
    await sign_in(browser, "OnCall", "jane.doe@aegis.test")

    raw = browser.cookies[SESSION_COOKIE]
    keys = await redis_client.keys(f"{KEY_PREFIX}*")
    assert keys == [KEY_PREFIX + hashlib.sha256(raw.encode()).hexdigest()]
    assert raw not in keys[0]
    stored = await redis_client.hgetall(keys[0])  # type: ignore[misc]
    assert (stored["email"], stored["roles"], stored["provider"]) == (
        "jane.doe@aegis.test",
        '["OnCall"]',
        "password",
    )
    # Redis deletes it by itself an hour after its 12-hour limit.
    ttl = timedelta(milliseconds=await redis_client.pttl(keys[0]))
    assert timedelta(hours=12, minutes=59) < ttl <= timedelta(hours=13)
    data = (await browser.get("/api/v1/auth/session")).json()["data"]
    idle = datetime.fromisoformat(data["idle_expires_at"]) - datetime.now(UTC)
    assert timedelta(minutes=29) < idle <= timedelta(minutes=30)


async def test_changes_need_the_csrf_header(browser: AsyncClient) -> None:
    csrf = await sign_in(browser)

    without = await browser.post("/api/v1/auth/logout")
    wrong = await browser.post("/api/v1/auth/logout", headers={CSRF_HEADER: "nope"})
    reading = await browser.get("/api/v1/auth/me")
    right = await browser.post("/api/v1/auth/logout", headers={CSRF_HEADER: csrf})

    assert (without.status_code, without.json()["error"]["code"]) == (403, "CSRF_FAILED")
    assert wrong.status_code == 403
    assert reading.json()["data"]["email"] == "operator@aegis.test"
    assert right.status_code == 200


async def test_session_endpoint_tells_the_console_who_and_when(browser: AsyncClient) -> None:
    csrf = await sign_in(browser, "Admin")
    data = (await browser.get("/api/v1/auth/session")).json()["data"]
    assert (data["email"], data["roles"], data["csrf_token"]) == (
        "admin@aegis.test",
        ["Admin"],
        csrf,
    )
    assert data["step_up_minutes"] == 15
    assert data["can_approve"] is True  # every role, for now (G29)


async def test_who_may_approve_is_one_setting(
    browser: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core.config import settings

    await sign_in(browser, "CodeOwner")
    assert (await browser.get("/api/v1/auth/session")).json()["data"]["can_approve"] is True
    monkeypatch.setattr(settings, "approval_roles", "Admin,Operator")
    assert (await browser.get("/api/v1/auth/session")).json()["data"]["can_approve"] is False


async def test_an_idle_session_expires_once_and_redis_then_deletes_it(
    browser: AsyncClient, redis_client: Redis, recording_auditor: RecordingAuthAuditor
) -> None:
    await sign_in(browser)
    key = stored_key(browser)
    await set_fields(redis_client, key, idle_expires_at=datetime.now(UTC) - timedelta(seconds=1))

    expired = await browser.get("/api/v1/auth/me")
    afterwards = await browser.get("/api/v1/auth/me")

    assert (expired.status_code, expired.json()["error"]["code"]) == (401, "SESSION_EXPIRED")
    assert (afterwards.status_code, afterwards.json()["error"]["code"]) == (401, "INVALID_SESSION")
    assert [e for e, _ in recording_auditor.events].count("AUTH_SESSION_EXPIRED") == 1
    assert await redis_client.hget(key, "revoked_reason") == "expired"  # type: ignore[misc]
    assert 0 < await redis_client.pttl(key) <= KEEP_ENDED.total_seconds() * 1000


async def test_the_absolute_limit_ends_even_an_active_session(
    browser: AsyncClient, redis_client: Redis
) -> None:
    await sign_in(browser)
    await set_fields(
        redis_client,
        stored_key(browser),
        absolute_expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    resp = await browser.get("/api/v1/auth/me")
    assert resp.json()["error"]["code"] == "SESSION_EXPIRED"


async def test_activity_slides_the_idle_expiry_but_background_polling_does_not(
    browser: AsyncClient, redis_client: Redis
) -> None:
    await sign_in(browser)
    key = stored_key(browser)
    now = datetime.now(UTC)
    await set_fields(
        redis_client,
        key,
        last_seen_at=now - timedelta(minutes=5),
        idle_expires_at=now + timedelta(minutes=25),
    )

    await browser.get("/api/v1/auth/me", headers={BACKGROUND_HEADER: "1"})
    polled = datetime.fromisoformat(await redis_client.hget(key, "idle_expires_at"))  # type: ignore[misc]
    await browser.get("/api/v1/auth/me")
    active = datetime.fromisoformat(await redis_client.hget(key, "idle_expires_at"))  # type: ignore[misc]

    assert polled - datetime.now(UTC) < timedelta(minutes=26)
    assert active - datetime.now(UTC) > timedelta(minutes=29)


async def test_signing_out_ends_the_session(
    browser: AsyncClient, redis_client: Redis, recording_auditor: RecordingAuthAuditor
) -> None:
    csrf = await sign_in(browser)
    raw = browser.cookies[SESSION_COOKIE]
    key = stored_key(browser)

    out = await browser.post("/api/v1/auth/logout", headers={CSRF_HEADER: csrf})
    reused = await browser.get("/api/v1/auth/me", headers={"Cookie": f"{SESSION_COOKIE}={raw}"})

    assert out.json()["data"]["logout_url"] is None
    assert reused.json()["error"]["code"] == "INVALID_SESSION"
    assert await redis_client.hget(key, "revoked_reason") == "signed_out"  # type: ignore[misc]
    assert 0 < await redis_client.pttl(key) <= KEEP_ENDED.total_seconds() * 1000
    assert ("AUTH_SIGN_OUT", "operator@aegis.test") in recording_auditor.events


async def test_once_redis_has_deleted_a_session_its_cookie_signs_nobody_in(
    browser: AsyncClient, redis_client: Redis
) -> None:
    await sign_in(browser)
    await redis_client.pexpire(stored_key(browser), 1)
    await asyncio.sleep(0.05)

    resp = await browser.get("/api/v1/auth/me")

    assert (resp.status_code, resp.json()["error"]["code"]) == (401, "INVALID_SESSION")
    assert await redis_client.keys(f"{KEY_PREFIX}*") == []


async def test_an_admin_can_end_every_session_of_one_person(session_store: SessionStore) -> None:
    now = datetime.now(UTC)
    raws = [
        (
            await session_store.create(
                provider="password",
                subject="jane@aegis.test",
                email="jane@aegis.test",
                name="Jane",
                roles=["Operator"],
                auth_time=now,
            )
        )[0]
        for _ in range(2)
    ]

    ended = await session_store.revoke_all("JANE@aegis.test")

    assert ended == 2
    for raw in raws:
        assert (await session_store.resolve(raw)).problem == "revoked"
    assert await session_store.revoke_all("jane@aegis.test") == 0


@pytest.fixture
def unreachable_redis() -> Iterator[None]:
    store = SessionStore(Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.5))
    app.dependency_overrides[get_session_store] = lambda: store
    yield
    app.dependency_overrides.pop(get_session_store, None)


async def test_without_redis_nobody_is_let_in(
    browser: AsyncClient, unreachable_redis: None
) -> None:
    with_cookie = await browser.get(
        "/api/v1/auth/me", headers={"Cookie": f"{SESSION_COOKIE}=anything"}
    )

    assert (with_cookie.status_code, with_cookie.json()["error"]["code"]) == (
        503,
        "SESSIONS_UNAVAILABLE",
    )


# --- A fresh sign-in for a sensitive command (PostgreSQL, for the kill switch) ---


async def test_a_stale_sign_in_must_be_confirmed_for_sensitive_commands(
    db_browser: AsyncClient,
    redis_client: Redis,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await add_with_password(session_factory, "admin@aegis.test", ["Admin"], PASSWORD)
    csrf = await sign_in(db_browser, "Admin")
    await set_fields(
        redis_client, stored_key(db_browser), auth_time=datetime.now(UTC) - timedelta(hours=1)
    )
    headers = {CSRF_HEADER: csrf}

    stale = await db_browser.post(
        "/api/v1/killswitch:release", json={"reason": "All clear"}, headers=headers
    )
    wrong = await db_browser.post(
        "/api/v1/auth/confirm", json={"password": "not-the-password"}, headers=headers
    )
    confirmed = await db_browser.post(
        "/api/v1/auth/confirm", json={"password": PASSWORD}, headers=headers
    )
    fresh = await db_browser.post(
        "/api/v1/killswitch:release", json={"reason": "All clear"}, headers=headers
    )

    assert (stale.status_code, stale.json()["error"]["code"]) == (401, "STEP_UP_REQUIRED")
    assert (wrong.status_code, wrong.json()["error"]["code"]) == (401, "INVALID_CREDENTIALS")
    assert confirmed.status_code == 200
    # Past the sign-in check now; the switch was simply already off.
    assert (fresh.status_code, fresh.json()["error"]["code"]) == (409, "KILLSWITCH_ALREADY_OFF")
    assert await audit_count(session_factory, "AUTH_STEP_UP") == 1
