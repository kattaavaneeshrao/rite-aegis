"""Entra sign-in (story 02) against a stand-in for Entra: its token endpoint and signing keys
are served by httpx's mock transport, with an RSA key made for the test. The real Entra is
tried once the app registration exists (decision E4). Entra says who someone is; only a person
an Admin added gets in, with the roles the Admin gave them (story A-02)."""

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from httpx import AsyncClient
from jwt.algorithms import RSAAlgorithm
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.v1.auth import get_directory_client, get_entra_client
from app.core.config import settings
from app.main import app
from app.models.person import Person
from app.schemas.audit import AuditActor
from app.services import sso_nonce
from app.services.directory import PHOTO_MAX_BYTES, DirectoryClient
from app.services.oidc import (
    EntraClient,
    SignInError,
    challenge_for,
    decode_state,
    encode_state,
    new_sign_in_state,
    safe_return_path,
)
from app.services.people import add_person
from app.services.sessions import SESSION_COOKIE
from tests.conftest import RecordingAuthAuditor
from tests.helpers import auth_headers
from tests.incident_helpers import audit_count

GRAPH_TOKEN = "graph-access-token"
PHOTO = b"\xff\xd8\xff\xe0 a small jpeg"
TENANT = "11111111-2222-3333-4444-555555555555"
CLIENT = "aegis-console"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
PRIVATE_PEM = KEY.private_bytes(
    serialization.Encoding.PEM,
    serialization.PrivateFormat.PKCS8,
    serialization.NoEncryption(),
).decode()
PUBLIC_JWK = {
    **RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True),
    "alg": "RS256",
    "kid": "entra-test",
}


def id_token(nonce: str, **changes: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "aud": CLIENT,
        "tid": TENANT,
        "iat": now,
        "nbf": now,
        "exp": now + 3600,
        "nonce": nonce,
        "oid": "object-id-1",
        "sub": "subject-1",
        "preferred_username": "Jane.Doe@rite.digital",
        "name": "Jane Doe",
        "groups": ["unrelated-group"],
        **changes,
    }
    return jwt.encode(claims, PRIVATE_PEM, algorithm="RS256", headers={"kid": "entra-test"})


class FakeEntra:
    """Answers Entra's token and keys endpoints with whatever the test sets up."""

    def __init__(self) -> None:
        self.issue: Callable[[], str] = lambda: id_token("unset")
        self.token_status = 200
        self.forms: list[dict[str, list[str]]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/discovery/v2.0/keys"):
            return httpx.Response(200, json={"keys": [PUBLIC_JWK]})
        if request.url.path.endswith("/oauth2/v2.0/token"):
            self.forms.append(parse_qs(request.content.decode()))
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            tokens = {"id_token": self.issue(), "access_token": GRAPH_TOKEN, "token_type": "Bearer"}
            return httpx.Response(200, json=tokens)
        return httpx.Response(404)

    def client(self) -> EntraClient:
        return EntraClient(
            tenant_id=TENANT,
            client_id=CLIENT,
            client_secret="secret",
            redirect_uri="https://console.test/api/v1/auth/callback",
            transport=httpx.MockTransport(self.handler),
        )


class FakeGraph:
    """Answers Graph's /me, /me/manager and /me/photos for the person signing in."""

    def __init__(self) -> None:
        self.down = False
        self.manager = True
        self.photo: bytes | None = PHOTO
        self.tokens: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.tokens.append(request.headers.get("authorization", ""))
        if self.down:
            return httpx.Response(503)
        path = request.url.path
        if path.endswith("/me"):
            return httpx.Response(
                200,
                json={
                    "displayName": "Jane Doe",
                    "mail": "Jane.Doe@rite.digital",
                    "jobTitle": "Support Engineer",
                    "department": "Managed Services",
                    "officeLocation": "Hyderabad",
                    "city": "Hyderabad",
                    "country": "India",
                    "businessPhones": ["+91 40 0000 0000"],
                    "employeeId": None,
                },
            )
        if path.endswith("/me/manager"):
            if not self.manager:
                return httpx.Response(404)
            manager = {"displayName": "Maria Costa", "mail": "maria@rite.digital"}
            return httpx.Response(200, json=manager)
        if path.endswith("/$value") and self.photo is not None:
            return httpx.Response(200, content=self.photo, headers={"content-type": "image/jpeg"})
        return httpx.Response(404)

    def client(self) -> DirectoryClient:
        return DirectoryClient(transport=httpx.MockTransport(self.handler))


# --- No database ---


async def test_the_directory_profile_is_read_from_graph() -> None:
    graph = FakeGraph()
    profile, photo = await graph.client().read(GRAPH_TOKEN)

    assert profile is not None and photo is not None
    assert (profile.name, profile.email, profile.job_title) == (
        "Jane Doe",
        "jane.doe@rite.digital",
        "Support Engineer",
    )
    assert profile.business_phone == "+91 40 0000 0000"
    assert profile.employee_id is None
    assert profile.manager is not None and profile.manager.name == "Maria Costa"
    assert (photo.content_type, photo.data) == ("image/jpeg", PHOTO)
    assert set(graph.tokens) == {f"Bearer {GRAPH_TOKEN}"}


async def test_a_missing_manager_or_photo_is_left_out_and_graph_down_gives_nothing() -> None:
    graph = FakeGraph()
    graph.manager, graph.photo = False, None
    profile, photo = await graph.client().read(GRAPH_TOKEN)
    assert profile is not None and profile.manager is None and photo is None

    graph.photo = b"x" * (PHOTO_MAX_BYTES + 1)
    assert (await graph.client().read(GRAPH_TOKEN))[1] is None

    graph.down = True
    assert await graph.client().read(GRAPH_TOKEN) == (None, None)


def test_sign_in_asks_for_graphs_user_read() -> None:
    query = parse_qs(
        urlsplit(FakeEntra().client().authorize_url(new_sign_in_state("/", step_up=False))).query
    )
    assert "User.Read" in query["scope"][0].split()


def test_the_authorisation_request_uses_pkce_and_step_up_forces_a_new_sign_in() -> None:
    entra = FakeEntra().client()
    state = new_sign_in_state("/approvals", step_up=False)
    query = parse_qs(urlsplit(entra.authorize_url(state)).query)
    assert query["code_challenge"] == [challenge_for(state.verifier)]
    assert query["code_challenge_method"] == ["S256"]
    assert (query["state"], query["nonce"]) == ([state.state], [state.nonce])
    assert "prompt" not in query

    step_up = parse_qs(urlsplit(entra.authorize_url(new_sign_in_state("/", step_up=True))).query)
    assert (step_up["prompt"], step_up["max_age"]) == (["login"], ["0"])


def test_the_sign_in_state_cookie_is_checked() -> None:
    state = new_sign_in_state("/", step_up=False)
    cookie = encode_state(state)
    assert decode_state(cookie, state.state) == state

    with pytest.raises(SignInError, match="tampered") as tampered:
        decode_state(cookie[:-1] + ("0" if cookie[-1] != "0" else "1"), state.state)
    assert tampered.value.code == "STATE_INVALID"
    with pytest.raises(SignInError) as mismatch:
        decode_state(cookie, "another-state")
    assert mismatch.value.code == "STATE_MISMATCH"
    with pytest.raises(SignInError) as missing:
        decode_state(None, state.state)
    assert missing.value.code == "STATE_MISSING"


@pytest.mark.parametrize(
    ("path", "safe"),
    [
        ("/approvals?state=pending", "/approvals?state=pending"),
        ("//evil.example/x", "/"),
        ("https://evil.example/", "/"),
        ("/\\evil.example", "/"),
        (None, "/"),
    ],
)
def test_sign_in_only_returns_to_this_site(path: str | None, safe: str) -> None:
    assert safe_return_path(path) == safe


async def test_a_valid_sign_in_says_who_someone_is() -> None:
    fake = FakeEntra()
    state = new_sign_in_state("/", step_up=False)
    fake.issue = lambda: id_token(state.nonce)

    identity = await fake.client().sign_in("auth-code", state)

    assert (identity.email, identity.name) == ("jane.doe@rite.digital", "Jane Doe")
    assert identity.subject == "object-id-1"
    [form] = fake.forms
    assert form["code_verifier"] == [state.verifier]
    assert form["code"] == ["auth-code"]


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"nonce": "someone-elses"}, "NONCE_MISMATCH"),
        ({"aud": "another-app"}, "INVALID_ID_TOKEN"),
        ({"iss": "https://login.microsoftonline.com/other/v2.0"}, "INVALID_ID_TOKEN"),
        ({"exp": int(time.time()) - 600}, "INVALID_ID_TOKEN"),
        ({"preferred_username": None, "email": None}, "NO_EMAIL"),
    ],
)
async def test_bad_sign_ins_are_refused(changes: dict[str, Any], code: str) -> None:
    fake = FakeEntra()
    state = new_sign_in_state("/", step_up=False)
    fake.issue = lambda: id_token(**{"nonce": state.nonce, **changes})

    with pytest.raises(SignInError) as refused:
        await fake.client().sign_in("auth-code", state)

    assert refused.value.code == code


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _forged(nonce: str, alg: str, key: bytes | None) -> str:
    """Valid claims, signed with `alg` and `key` by hand: no library signs these."""
    claims = jwt.decode(id_token(nonce), options={"verify_signature": False})
    head = _b64(json.dumps({"alg": alg, "typ": "JWT", "kid": "entra-test"}).encode())
    body = _b64(json.dumps(claims).encode())
    signature = hmac.new(key, f"{head}.{body}".encode(), hashlib.sha256).digest() if key else b""
    return f"{head}.{body}.{_b64(signature)}"


def _hs256_with_the_public_key(nonce: str) -> str:
    # Algorithm confusion (CVE-2024-33663): HS256 keyed with the tenant's public key.
    public = KEY.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    return _forged(nonce, "HS256", public)


def _unsigned(nonce: str) -> str:
    return _forged(nonce, "none", None)


def _signed_with_an_unknown_kid(nonce: str) -> str:
    claims = jwt.decode(id_token(nonce), options={"verify_signature": False})
    return jwt.encode(claims, PRIVATE_PEM, algorithm="RS256", headers={"kid": "other"})


@pytest.mark.parametrize(
    "forge",
    [_hs256_with_the_public_key, _unsigned, _signed_with_an_unknown_kid],
    ids=["hs256-with-public-key", "alg-none", "unknown-kid"],
)
async def test_a_forged_id_token_is_refused(forge: Callable[[str], str]) -> None:
    fake = FakeEntra()
    state = new_sign_in_state("/", step_up=False)
    fake.issue = lambda: forge(state.nonce)

    with pytest.raises(SignInError) as refused:
        await fake.client().sign_in("auth-code", state)

    assert refused.value.code == "INVALID_ID_TOKEN"


async def test_a_refused_code_exchange_is_reported() -> None:
    fake = FakeEntra()
    fake.token_status = 400
    with pytest.raises(SignInError) as refused:
        await fake.client().sign_in("bad-code", new_sign_in_state("/", step_up=False))
    assert refused.value.code == "TOKEN_EXCHANGE_FAILED"


# --- The whole round trip through the API, with sessions in Redis ---


@pytest.fixture
def graph() -> Iterator[FakeGraph]:
    fake = FakeGraph()
    app.dependency_overrides[get_directory_client] = fake.client
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_directory_client, None)


@pytest.fixture
def entra(monkeypatch: pytest.MonkeyPatch, graph: FakeGraph) -> Iterator[FakeEntra]:
    fake = FakeEntra()
    monkeypatch.setattr(settings, "sign_in_methods", ["password", "microsoft"])
    app.dependency_overrides[get_entra_client] = fake.client
    try:
        yield fake
    finally:
        app.dependency_overrides.pop(get_entra_client, None)


@pytest.fixture
async def jane(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Jane, added by an Admin as an Operator."""
    async with session_factory() as session:
        await add_person(
            session,
            email="Jane.Doe@rite.digital",
            name="Jane Doe",
            roles=["Operator"],
            actor=AuditActor.user("admin@aegis.test"),
            reason="Joins support",
        )
        await session.commit()


async def _sign_in(browser: AsyncClient, entra: FakeEntra) -> None:
    started = await browser.get("/api/v1/auth/login", params={"return_to": "/"})
    query = parse_qs(urlsplit(started.headers["location"]).query)
    entra.issue = lambda: id_token(query["nonce"][0])
    back = await browser.get(
        "/api/v1/auth/callback", params={"code": "auth-code", "state": query["state"][0]}
    )
    assert back.status_code == 303


async def test_the_directory_profile_and_photo_are_kept_in_the_session(
    db_browser: AsyncClient, entra: FakeEntra, jane: None
) -> None:
    browser = db_browser
    await _sign_in(browser, entra)

    profile = (await browser.get("/api/v1/auth/profile")).json()["data"]
    assert (profile["job_title"], profile["manager"]["name"], profile["has_photo"]) == (
        "Support Engineer",
        "Maria Costa",
        True,
    )
    photo = await browser.get("/api/v1/auth/photo")
    assert (photo.status_code, photo.content, photo.headers["content-type"]) == (
        200,
        PHOTO,
        "image/jpeg",
    )
    assert photo.headers["cache-control"] == "private, max-age=3600"

    csrf = (await browser.get("/api/v1/auth/session")).json()["data"]["csrf_token"]
    await browser.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf})
    assert (await browser.get("/api/v1/auth/photo")).status_code == 401


async def test_graph_down_still_signs_in_without_a_profile(
    db_browser: AsyncClient, entra: FakeEntra, graph: FakeGraph, jane: None
) -> None:
    browser = db_browser
    graph.down = True
    await _sign_in(browser, entra)

    assert (await browser.get("/api/v1/auth/session")).status_code == 200
    missing = await browser.get("/api/v1/auth/profile")
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "PROFILE_NOT_FOUND")
    assert (await browser.get("/api/v1/auth/photo")).status_code == 404


async def test_a_password_sign_in_has_no_directory_profile(browser: AsyncClient) -> None:
    headers = await auth_headers(browser)
    assert (await browser.get("/api/v1/auth/profile", headers=headers)).status_code == 404


async def test_signing_in_with_entra_starts_a_session_with_the_roles_an_admin_gave(
    db_browser: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    entra: FakeEntra,
    jane: None,
) -> None:
    browser = db_browser
    started = await browser.get("/api/v1/auth/login", params={"return_to": "/approvals"})
    assert started.status_code == 302
    query = parse_qs(urlsplit(started.headers["location"]).query)
    entra.issue = lambda: id_token(query["nonce"][0])

    back = await browser.get(
        "/api/v1/auth/callback", params={"code": "auth-code", "state": query["state"][0]}
    )

    assert back.status_code == 303
    assert back.headers["location"] == "/approvals"
    assert SESSION_COOKIE in browser.cookies
    session = (await browser.get("/api/v1/auth/session")).json()["data"]
    assert (session["email"], session["roles"], session["provider"]) == (
        "jane.doe@rite.digital",
        ["Operator"],
        "entra",
    )
    assert await audit_count(session_factory, "AUTH_SIGN_IN") == 1


async def test_someone_no_admin_added_is_turned_away(
    db_browser: AsyncClient, session_factory: async_sessionmaker[AsyncSession], entra: FakeEntra
) -> None:
    started = await db_browser.get("/api/v1/auth/login", params={"return_to": "/"})
    query = parse_qs(urlsplit(started.headers["location"]).query)
    entra.issue = lambda: id_token(query["nonce"][0])

    back = await db_browser.get(
        "/api/v1/auth/callback", params={"code": "auth-code", "state": query["state"][0]}
    )

    assert (back.status_code, back.headers["location"]) == (303, "/?signin_error=NOT_A_PERSON")
    assert SESSION_COOKIE not in db_browser.cookies
    assert await audit_count(session_factory, "AUTH_ACCESS_DENIED") == 1


async def test_microsoft_sign_in_is_off_unless_chosen(browser: AsyncClient) -> None:
    assert (await browser.get("/api/v1/auth/login")).status_code == 404


async def test_a_callback_without_its_state_cookie_is_refused_and_audited(
    browser: AsyncClient,
    recording_auditor: RecordingAuthAuditor,
    entra: FakeEntra,
) -> None:
    back = await browser.get("/api/v1/auth/callback", params={"code": "x", "state": "forged"})

    assert back.status_code == 303
    assert back.headers["location"] == "/?signin_error=STATE_MISSING"
    assert SESSION_COOKIE not in browser.cookies
    assert entra.forms == []
    assert recording_auditor.events == [("AUTH_ACCESS_DENIED", "anonymous")]


# --- The browser's sign-in: the console swaps Entra's code itself and hands over the ID token ---

NONCE = "browser-nonce-1234"


async def start_sso(browser: AsyncClient) -> str:
    """What the console does first: ask for this sign-in's nonce (and get the cookie)."""
    started = await browser.post("/api/v1/auth/microsoft/start")
    assert started.status_code == 200, started.text
    return str(started.json()["data"]["nonce"])


async def test_the_browsers_id_token_starts_a_session_for_someone_an_admin_added(
    db_browser: AsyncClient, entra: FakeEntra, jane: None
) -> None:
    nonce = await start_sso(db_browser)
    signed = await db_browser.post(
        "/api/v1/auth/microsoft",
        json={"id_token": id_token(nonce), "access_token": GRAPH_TOKEN},
    )
    assert signed.status_code == 200, signed.text
    session = signed.json()["data"]
    assert (session["email"], session["roles"], session["provider"]) == (
        "jane.doe@rite.digital",
        ["Operator"],
        "entra",
    )
    assert SESSION_COOKIE in db_browser.cookies
    assert (await db_browser.get("/api/v1/auth/session")).status_code == 200


@pytest.mark.parametrize(
    ("changes", "own_nonce", "code"),
    [
        ({}, False, "NONCE_MISMATCH"),
        ({"aud": "another-app"}, True, "INVALID_ID_TOKEN"),
        ({"iss": "https://login.microsoftonline.com/other/v2.0"}, True, "INVALID_ID_TOKEN"),
        ({"preferred_username": "stranger@rite.digital"}, True, "NOT_A_PERSON"),
        ({"iat": int(time.time()) - 3600}, True, "ID_TOKEN_STALE"),
    ],
)
async def test_an_id_token_that_is_not_this_tenants_or_not_for_an_added_person_gets_nobody_in(
    db_browser: AsyncClient,
    entra: FakeEntra,
    jane: None,
    changes: dict[str, Any],
    own_nonce: bool,
    code: str,
) -> None:
    nonce = await start_sso(db_browser)
    token = id_token(nonce if own_nonce else "someone-elses-nonce", **changes)
    refused = await db_browser.post("/api/v1/auth/microsoft", json={"id_token": token})
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, code)
    assert SESSION_COOKIE not in db_browser.cookies


async def test_someone_turned_off_cannot_sign_in_with_microsoft(
    db_browser: AsyncClient,
    session_factory: async_sessionmaker[AsyncSession],
    entra: FakeEntra,
    jane: None,
) -> None:
    async with session_factory() as db:
        person = await db.scalar(select(Person).where(Person.email == "jane.doe@rite.digital"))
        assert person is not None
        person.active = False
        await db.commit()
    nonce = await start_sso(db_browser)
    refused = await db_browser.post("/api/v1/auth/microsoft", json={"id_token": id_token(nonce)})
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "NOT_A_PERSON")


async def test_the_console_is_told_which_tenant_and_app_to_sign_in_with(
    browser: AsyncClient, entra: FakeEntra
) -> None:
    config = (await browser.get("/api/v1/auth/config")).json()["data"]
    assert config["microsoft"] == {
        "tenant_id": settings.entra_tenant_id,
        "client_id": settings.entra_client_id,
    }


async def test_a_stolen_id_token_with_its_own_nonce_but_no_start_cookie_is_refused(
    db_browser: AsyncClient, entra: FakeEntra, jane: None
) -> None:
    """The attacker has the token (and the nonce inside it), nothing else."""
    refused = await db_browser.post(
        "/api/v1/auth/microsoft", json={"id_token": id_token(NONCE), "nonce": NONCE}
    )
    assert (refused.status_code, refused.json()["error"]["code"]) == (403, "SSO_START_MISSING")
    assert "reload the console" in refused.json()["error"]["message"]
    assert SESSION_COOKIE not in db_browser.cookies


async def test_a_nonce_works_once(db_browser: AsyncClient, entra: FakeEntra, jane: None) -> None:
    nonce = await start_sso(db_browser)
    cookie = db_browser.cookies[sso_nonce.SSO_COOKIE]
    first = await db_browser.post("/api/v1/auth/microsoft", json={"id_token": id_token(nonce)})
    assert first.status_code == 200
    db_browser.cookies.set(sso_nonce.SSO_COOKIE, cookie)  # an attacker replaying the cookie too
    again = await db_browser.post(
        "/api/v1/auth/microsoft", json={"id_token": id_token(nonce, jti="other")}
    )
    assert (again.status_code, again.json()["error"]["code"]) == (403, "SSO_NONCE_EXPIRED")


async def test_an_id_token_cannot_be_used_twice(redis_client: Redis) -> None:
    token = id_token("any-nonce")
    claims: dict[str, object] = {"exp": time.time() + 600}
    await sso_nonce.mark_used(redis_client, token, claims)
    with pytest.raises(SignInError) as replay:
        await sso_nonce.mark_used(redis_client, token, claims)
    assert replay.value.code == "ID_TOKEN_REPLAYED"


async def test_the_start_cookie_is_signed_and_host_bound(
    db_browser: AsyncClient, entra: FakeEntra, jane: None
) -> None:
    started = await db_browser.post("/api/v1/auth/microsoft/start")
    header = started.headers["set-cookie"]
    assert header.startswith(sso_nonce.SSO_COOKIE + "=")
    assert all(flag in header for flag in ("HttpOnly", "Secure", "SameSite=lax"))
    assert sso_nonce.SSO_COOKIE.startswith("__Host-")
    nonce = started.json()["data"]["nonce"]

    db_browser.cookies.clear()
    db_browser.cookies.set(sso_nonce.SSO_COOKIE, "forged.cookie")
    forged = await db_browser.post("/api/v1/auth/microsoft", json={"id_token": id_token(nonce)})
    assert forged.json()["error"]["code"] == "SSO_START_MISSING"
