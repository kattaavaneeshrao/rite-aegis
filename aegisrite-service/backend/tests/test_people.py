"""People and passwords (story A-02): an Admin adds people with their roles and hands them a
one-time link to choose a password; password sign-in, its lock, the first Admin from .env,
resets and changing your own password.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import hashlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient, Response
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.models.audit import AuditBlock
from app.models.person import PasswordLink, Person
from app.services.passwords import hash_password, password_problem, verify_password
from app.services.people import ensure_first_admin
from app.services.sessions import KEY_PREFIX, SESSION_COOKIE
from tests.helpers import auth_headers
from tests.incident_helpers import audit_count
from tests.people_helpers import PASSWORD, add_with_password

# --- No database ---


def test_a_password_is_kept_only_as_a_salted_hash() -> None:
    stored = hash_password(PASSWORD)
    assert PASSWORD not in stored and stored.startswith("scrypt$")
    assert stored != hash_password(PASSWORD)  # salted
    assert verify_password(PASSWORD, stored)
    assert not verify_password(PASSWORD + "!", stored)
    assert not verify_password(PASSWORD, None)
    assert not verify_password(PASSWORD, "md5$whatever")


@pytest.mark.parametrize(
    ("password", "problem"),
    [
        ("short", "at least"),
        ("jane@rite.digital", "your email"),
        ("aaaaaaaaaaaaaaaa", "different characters"),
        ("x" * 300, "at most"),
    ],
)
def test_a_new_password_must_be_good_enough(password: str, problem: str) -> None:
    found = password_problem(password, email="jane@rite.digital")
    assert found is not None and problem in found
    assert password_problem(PASSWORD, email="jane@rite.digital") is None


# --- Signing in with a password ---


async def login(client: AsyncClient, email: str, password: str = PASSWORD) -> dict[str, object]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": password})
    return {"status": resp.status_code, **resp.json()}


async def test_signing_in_sets_a_hardened_cookie_and_starts_a_session(
    db_browser: AsyncClient,
    redis_client: Redis,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await add_with_password(session_factory, "jane.doe@aegis.test", ["OnCall"])

    resp = await db_browser.post(
        "/api/v1/auth/login", json={"email": "Jane.Doe@aegis.test", "password": PASSWORD}
    )

    assert resp.status_code == 200, resp.text
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=")
    for flag in ("httponly", "secure", "samesite=lax", "path=/"):
        assert flag in cookie.lower()
    session = resp.json()["data"]["session"]
    assert (session["email"], session["roles"], session["provider"]) == (
        "jane.doe@aegis.test",
        ["OnCall"],
        "password",
    )
    assert len(await redis_client.keys(f"{KEY_PREFIX}*")) == 1
    assert await audit_count(session_factory, "AUTH_SIGN_IN") == 1
    async with session_factory() as db:
        person = await db.scalar(select(Person).where(Person.email == "jane.doe@aegis.test"))
    assert person is not None and person.last_sign_in_at is not None


async def test_signing_in_again_replaces_the_browsers_session(
    db_browser: AsyncClient,
    redis_client: Redis,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    await add_with_password(session_factory, "ops@aegis.test", ["Operator"])
    await db_browser.post(
        "/api/v1/auth/login", json={"email": "ops@aegis.test", "password": PASSWORD}
    )
    first = db_browser.cookies[SESSION_COOKIE]
    await db_browser.post(
        "/api/v1/auth/login", json={"email": "ops@aegis.test", "password": PASSWORD}
    )

    assert db_browser.cookies[SESSION_COOKIE] != first
    old = KEY_PREFIX + hashlib.sha256(first.encode()).hexdigest()
    assert await redis_client.hget(old, "revoked_reason") == "replaced"  # type: ignore[misc]


async def test_a_wrong_password_or_an_unknown_email_says_the_same(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await add_with_password(session_factory, "ops@aegis.test", ["Operator"])

    wrong = await login(db_client, "ops@aegis.test", "not the password")
    nobody = await login(db_client, "nobody@aegis.test")

    for answer in (wrong, nobody):
        assert answer["status"] == 401
        assert answer["error"]["code"] == "INVALID_CREDENTIALS"  # type: ignore[index]
    assert await audit_count(session_factory, "AUTH_ACCESS_DENIED") == 2


async def test_too_many_wrong_passwords_lock_the_account(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "sign_in_max_failures", 3)
    await add_with_password(session_factory, "ops@aegis.test", ["Operator"])

    for _ in range(3):
        assert (await login(db_client, "ops@aegis.test", "guess"))["status"] == 401
    locked = await login(db_client, "ops@aegis.test")  # even the right one, for now

    error = locked["error"]
    assert isinstance(error, dict) and error["code"] == "INVALID_CREDENTIALS"  # same as a wrong one
    assert await audit_count(session_factory, "ACCOUNT_LOCKED") == 1
    async with session_factory() as db:
        person = await db.scalar(select(Person).where(Person.email == "ops@aegis.test"))
        assert person is not None and person.locked_until is not None
        person.locked_until = datetime.now(UTC) - timedelta(seconds=1)
        await db.commit()
    assert (await login(db_client, "ops@aegis.test"))["status"] == 200


async def test_someone_turned_off_cant_sign_in(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    person_id = await add_with_password(session_factory, "ops@aegis.test", ["Operator"])
    async with session_factory() as db:
        person = await db.get(Person, person_id)
        assert person is not None
        person.active = False
        await db.commit()
    assert (await login(db_client, "ops@aegis.test"))["status"] == 401


# --- The first Admin, from .env ---


async def test_the_first_admin_chooses_their_own_password_at_the_first_sign_in(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as db:
        assert await ensure_first_admin(db) is not None
        await db.commit()
    async with session_factory() as db:
        assert await ensure_first_admin(db) is None  # an active Admin exists now

    first = await login(db_client, settings.admin_email, settings.admin_initial_password)
    data = first["data"]
    assert first["status"] == 200 and data["session"] is None  # type: ignore[index]
    token = data["change_password_token"]  # type: ignore[index]
    link = await db_client.get(f"/api/v1/auth/password-link/{token}")
    assert link.json()["data"]["purpose"] == "first_sign_in"

    same = await db_client.post(
        "/api/v1/auth/password-link",
        json={"token": token, "new_password": settings.admin_initial_password},
    )
    assert same.json()["error"]["code"] == "PASSWORD_SAME"
    chosen = await db_client.post(
        "/api/v1/auth/password-link", json={"token": token, "new_password": PASSWORD}
    )
    assert chosen.status_code == 200, chosen.text

    again = await db_client.post(
        "/api/v1/auth/password-link", json={"token": token, "new_password": PASSWORD + "2"}
    )
    assert (again.status_code, again.json()["error"]["code"]) == (410, "LINK_INVALID")
    assert (await login(db_client, settings.admin_email, settings.admin_initial_password))[
        "status"
    ] == 401
    signed_in = await login(db_client, settings.admin_email)
    assert signed_in["data"]["session"]["roles"] == ["Admin"]  # type: ignore[index]


# --- An Admin's People page ---


async def test_an_admin_adds_someone_who_then_chooses_their_password(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    admin = await auth_headers(db_client, "Admin")
    body = {
        "email": "New.Person@aegis.test",
        "name": "New Person",
        "roles": ["OnCall", "Operator"],
        "reason": "Joins the on-call rota",
    }
    operator = await auth_headers(db_client, "Operator")
    assert (await db_client.post("/api/v1/people", json=body, headers=operator)).status_code == 403

    added = await db_client.post("/api/v1/people", json=body, headers=admin)
    assert added.status_code == 201, added.text
    data = added.json()["data"]
    assert (data["person"]["email"], data["person"]["roles"], data["person"]["has_password"]) == (
        "new.person@aegis.test",
        ["Operator", "OnCall"],
        False,
    )
    token = data["link"]["token"]
    assert data["link"]["purpose"] == "welcome"
    async with session_factory() as db:
        stored = await db.scalar(select(PasswordLink.token_hash))
        ledger = [b.payload for b in (await db.execute(select(AuditBlock))).scalars()]
    assert stored != token and token not in str(ledger)  # only its hash is kept, and not there

    twice = await db_client.post("/api/v1/people", json=body, headers=admin)
    assert (twice.status_code, twice.json()["error"]["code"]) == (409, "PERSON_EXISTS")

    weak = await db_client.post(
        "/api/v1/auth/password-link", json={"token": token, "new_password": "short"}
    )
    assert weak.json()["error"]["code"] == "PASSWORD_WEAK"
    await db_client.post(
        "/api/v1/auth/password-link", json={"token": token, "new_password": PASSWORD}
    )
    signed_in = await login(db_client, "new.person@aegis.test")
    assert signed_in["data"]["session"]["roles"] == ["Operator", "OnCall"]  # type: ignore[index]

    listed = (await db_client.get("/api/v1/people", headers=admin)).json()["data"]
    assert [(p["email"], p["has_password"]) for p in listed] == [("new.person@aegis.test", True)]


async def test_changing_someones_roles_ends_their_sessions(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    person_id = await add_with_password(session_factory, "ops@aegis.test", ["Operator"])
    theirs = await auth_headers(db_client, "Operator", email="ops@aegis.test")
    admin = await auth_headers(db_client, "Admin")

    changed = await db_client.patch(
        f"/api/v1/people/{person_id}",
        json={"roles": ["SecOps"], "reason": "Moves to security"},
        headers=admin,
    )

    assert changed.json()["data"]["roles"] == ["SecOps"]
    assert (await db_client.get("/api/v1/auth/me", headers=theirs)).status_code == 401
    nothing = await db_client.patch(
        f"/api/v1/people/{person_id}", json={"roles": ["SecOps"], "reason": "Again"}, headers=admin
    )
    assert nothing.json()["error"]["code"] == "NOTHING_TO_CHANGE"
    unknown = await db_client.patch(
        f"/api/v1/people/{uuid.uuid4()}", json={"active": False, "reason": "Who?"}, headers=admin
    )
    assert unknown.status_code == 404
    assert await audit_count(session_factory, "PERSON_CHANGED") == 1


async def test_the_last_active_admin_stays_one(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    only = await add_with_password(session_factory, "admin@aegis.test", ["Admin"])
    admin = await auth_headers(db_client, "Admin")

    for change in ({"active": False}, {"roles": ["Operator"]}):
        refused = await db_client.patch(
            f"/api/v1/people/{only}", json={**change, "reason": "Step down"}, headers=admin
        )
        assert (refused.status_code, refused.json()["error"]["code"]) == (409, "LAST_ADMIN")

    await add_with_password(session_factory, "second@aegis.test", ["Admin"])
    stepped_down = await db_client.patch(
        f"/api/v1/people/{only}", json={"roles": ["Operator"], "reason": "Step down"}, headers=admin
    )
    assert stepped_down.status_code == 200


async def test_an_admin_resets_someones_password(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    person_id = await add_with_password(session_factory, "ops@aegis.test", ["Operator"])
    theirs = await auth_headers(db_client, "Operator", email="ops@aegis.test")
    admin = await auth_headers(db_client, "Admin")

    reset = await db_client.post(
        f"/api/v1/people/{person_id}:reset-password",
        json={"reason": "Forgot it"},
        headers=admin,
    )

    assert reset.status_code == 200, reset.text
    link = reset.json()["data"]["link"]
    assert link["purpose"] == "reset"
    assert (await login(db_client, "ops@aegis.test"))["status"] == 401  # old password gone
    assert (await db_client.get("/api/v1/auth/me", headers=theirs)).status_code == 401
    await db_client.post(
        "/api/v1/auth/password-link",
        json={"token": link["token"], "new_password": "a brand new passphrase"},
    )
    assert (await login(db_client, "ops@aegis.test", "a brand new passphrase"))["status"] == 200
    assert await audit_count(session_factory, "PASSWORD_RESET") == 1
    assert await audit_count(session_factory, "PASSWORD_SET") == 1


async def test_changing_your_own_password_needs_the_current_one(
    db_client: AsyncClient, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await add_with_password(session_factory, "ops@aegis.test", ["Operator"])
    mine = await auth_headers(db_client, "Operator", email="ops@aegis.test")
    other_browser = await auth_headers(db_client, "Operator", email="ops@aegis.test")

    wrong = await db_client.post(
        "/api/v1/auth/password",
        json={"current_password": "nope", "new_password": "another good passphrase"},
        headers=mine,
    )
    changed = await db_client.post(
        "/api/v1/auth/password",
        json={"current_password": PASSWORD, "new_password": "another good passphrase"},
        headers=mine,
    )

    assert (wrong.status_code, wrong.json()["error"]["code"]) == (403, "WRONG_PASSWORD")
    assert changed.status_code == 200, changed.text
    assert (await db_client.get("/api/v1/auth/me", headers=other_browser)).status_code == 401
    assert (await login(db_client, "ops@aegis.test", "another good passphrase"))["status"] == 200
    assert changed.json()["data"]["csrf_token"]  # this browser carries on, on a new session


async def test_a_locked_account_looks_like_a_wrong_password(
    db_client: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "sign_in_max_failures", 2)
    await add_with_password(session_factory, "ops@aegis.test", ["Operator"])
    for _ in range(2):
        await login(db_client, "ops@aegis.test", "guess")
    locked = await login(db_client, "ops@aegis.test")
    wrong = await login(db_client, "ops@aegis.test", "guess")
    unknown = await login(db_client, "nobody@aegis.test", "guess")
    assert locked["status"] == wrong["status"] == unknown["status"] == 401
    assert locked["error"] == wrong["error"] == unknown["error"]


async def test_password_sign_in_is_throttled_per_address_and_overall(
    db_client: AsyncClient,
    redis_client: Redis,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.api.deps import get_credential_throttle
    from app.main import app
    from app.services.throttle import CredentialThrottle

    throttle = CredentialThrottle(
        redis_client,
        per_ip=3,
        overall=5,
        clock=lambda: 1_000_020.0,  # mid-window, so no roll-over
    )
    app.dependency_overrides[get_credential_throttle] = lambda: throttle
    monkeypatch.setattr(settings, "trusted_proxy_hops", 1)
    await add_with_password(session_factory, "ops@aegis.test", ["Operator"])

    async def attempt(ip: str) -> Response:
        return await db_client.post(
            "/api/v1/auth/login",
            json={"email": "ops@aegis.test", "password": "guess guess guess"},
            headers={"X-Forwarded-For": f"6.6.6.6, {ip}"},  # the first is client-written
        )

    assert [(await attempt("1.1.1.1")).status_code for _ in range(3)] == [401, 401, 401]
    blocked = await attempt("1.1.1.1")  # the spoofed first entry changes nothing
    assert blocked.status_code == 429 and int(blocked.headers["retry-after"]) >= 1
    assert blocked.json()["error"]["code"] == "TOO_MANY_ATTEMPTS"
    assert (await attempt("2.2.2.2")).status_code == 401  # another address: 5th overall
    assert (await attempt("3.3.3.3")).status_code == 429  # overall ceiling reached
    # The same throttle guards the set-password link endpoints, with its own counts.
    link = await db_client.get(f"/api/v1/auth/password-link/{'x' * 20}")
    assert link.status_code != 429


async def test_sign_in_fails_closed_without_redis(
    db_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from redis.exceptions import ConnectionError as RedisDown

    from app.api.deps import get_credential_throttle
    from app.main import app
    from app.services.throttle import CredentialThrottle

    class Down:
        def pipeline(self, **_: object) -> object:
            raise RedisDown("down")

    app.dependency_overrides[get_credential_throttle] = lambda: CredentialThrottle(
        Down(),  # type: ignore[arg-type]
        per_ip=5,
        overall=5,
    )
    resp = await db_client.post(
        "/api/v1/auth/login", json={"email": "ops@aegis.test", "password": "whatever-it-is"}
    )
    assert resp.status_code == 503
