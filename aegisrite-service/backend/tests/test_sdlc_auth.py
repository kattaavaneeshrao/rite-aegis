"""Who may call Aegis as the SDLC service: the signed, body-bound, single-use token.

Red team: replayed `jti`, expired and early tokens, wrong issuer or audience, algorithm confusion
(`none`, HS256 keyed with the public key), a body changed after signing, bodies over the limit, a
forged or tampered token, strange encodings, and the key set or Redis being down.

Database tests: skipped without TEST_DATABASE_URL, run in CI.
"""

import asyncio
import json
import time
from collections.abc import AsyncGenerator, Callable
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from app.api.v1 import sdlc as sdlc_api
from app.core.config import settings
from app.core.errors import register_error_handlers
from app.sdlc.auth import (
    RedisReplayStore,
    SdlcEventRequest,
    SdlcRequest,
    SdlcTokenVerifier,
    get_replay_store,
    get_sdlc_verifier,
)
from app.sdlc.jwks import (
    MAX_JWKS_BYTES,
    MIN_FORCED_REFRESH_SECONDS,
    HttpJwksSource,
    JwksUnavailableError,
)
from app.sdlc.jws import TokenError, b64url_encode, verify_token
from tests.sdlc_helpers import (  # noqa: F401  (the fixtures)
    ABSENT,
    AUDIENCE,
    ISSUER,
    BrokenReplayStore,
    SdlcClient,
    Signing,
    StaticJwksSource,
    gateways,
    jwks_source,
    sdlc,
    signing,
)

NOW = 1_800_000_000
EMPTY_CONTEXT = "/api/v1/sdlc/work-context/INC-NOT-THERE"


def code_of(response: httpx.Response) -> str:
    body = response.json()
    assert body["success"] is False and body["data"] is None
    return str(body["error"]["code"])


# --- the token, without a request ---


def verify(token: str, signing: Signing, *, body: bytes = b"", now: float = NOW) -> Any:  # noqa: F811
    return verify_token(
        token,
        signing.jwks(),
        issuer=ISSUER,
        audience=AUDIENCE,
        body=body,
        max_lifetime=60,
        skew=30,
        now=now,
    )


def test_a_good_token_gives_its_claims(signing: Signing) -> None:  # noqa: F811
    claims = verify(signing.token(b"{}", now=NOW), signing, body=b"{}")
    assert (claims.iss, claims.aud, claims.kid) == (ISSUER, AUDIENCE, signing.kid)
    assert claims.exp - claims.iat == 60 and len(claims.jti) == 32


@pytest.mark.parametrize(
    ("issued_offset", "ok"),
    [(0, True), (30, True), (31, False), (-30, True)],
    ids=["now", "30s ahead (skew)", "31s ahead", "30s behind"],
)
def test_iat_may_run_ahead_by_the_skew_only(signing: Signing, issued_offset: int, ok: bool) -> None:  # noqa: F811
    token = signing.token(now=NOW + issued_offset)
    if ok:
        verify(token, signing)
    else:
        with pytest.raises(TokenError) as raised:
            verify(token, signing)
        assert raised.value.code == "not_yet_valid"


@pytest.mark.parametrize(
    ("age_seconds", "ok"),
    [(60, True), (90, True), (91, False), (3600, False)],
    ids=[
        "just expired is no problem",
        "expired by the skew",
        "expired past the skew",
        "an hour old",
    ],
)
def test_exp_may_be_behind_by_the_skew_only(signing: Signing, age_seconds: int, ok: bool) -> None:  # noqa: F811
    token = signing.token(now=NOW - age_seconds)
    if ok:
        verify(token, signing)
    else:
        with pytest.raises(TokenError) as raised:
            verify(token, signing)
        assert raised.value.code == "expired"


@pytest.mark.parametrize(
    ("claims", "code"),
    [
        ({"exp": NOW + 61}, "lifetime_too_long"),
        ({"exp": NOW + 3600}, "lifetime_too_long"),
        ({"exp": NOW - 5}, "malformed"),  # expires before it was issued
        ({"iss": "someone-else"}, "wrong_issuer"),
        ({"iss": ABSENT}, "wrong_issuer"),
        ({"aud": "aegis-sdlc"}, "wrong_audience"),
        ({"aud": ["aegis", "another-service"]}, "wrong_audience"),
        ({"aud": ABSENT}, "wrong_audience"),
        ({"iat": ABSENT}, "malformed"),
        ({"exp": ABSENT}, "malformed"),
        ({"iat": "1800000000"}, "malformed"),
        ({"exp": True}, "malformed"),
        ({"iat": float(NOW)}, "malformed"),
        ({"jti": ABSENT}, "malformed"),
        ({"jti": ""}, "malformed"),
        ({"jti": "x" * 129}, "malformed"),
        ({"jti": "a b\r\nc"}, "malformed"),
        ({"jti": 12345}, "malformed"),
        ({"bh": ABSENT}, "body_mismatch"),
        ({"bh": "AAAA"}, "body_mismatch"),
        ({"bh": 7}, "body_mismatch"),
    ],
)
def test_each_wrong_claim_is_refused_with_its_own_code(
    signing: Signing,
    claims: dict[str, Any],
    code: str,  # noqa: F811
) -> None:
    with pytest.raises(TokenError) as raised:
        verify(signing.token(now=NOW, claims=claims), signing)
    assert raised.value.code == code


def test_an_audience_that_is_exactly_ours_in_a_list_is_accepted(signing: Signing) -> None:  # noqa: F811
    verify(signing.token(now=NOW, claims={"aud": [AUDIENCE]}), signing)


@pytest.mark.parametrize(
    "alg", ["none", "None", "NONE", "HS256", "HS512", "RS256", "ES256", "eddsa", "EdDSA ", ""]
)
def test_no_other_algorithm_is_accepted(signing: Signing, alg: str) -> None:  # noqa: F811
    with pytest.raises(TokenError) as raised:
        verify(signing.token(now=NOW, header={"alg": alg}), signing)
    assert raised.value.code == "bad_alg"


def test_an_unsigned_token_is_refused(signing: Signing) -> None:  # noqa: F811
    with pytest.raises(TokenError) as raised:
        verify(signing.unsigned_token(), signing, now=time.time())
    assert raised.value.code == "bad_alg"


def test_hs256_keyed_with_the_public_key_is_refused_before_any_key_is_used(
    signing: Signing,  # noqa: F811
) -> None:
    for secret in (signing.public_raw, b64url_encode(signing.public_raw).encode(), b""):
        with pytest.raises(TokenError) as raised:
            verify(signing.hmac_token(secret=secret or None), signing, now=time.time())
        assert raised.value.code == "bad_alg"


def test_a_missing_alg_is_refused(signing: Signing) -> None:  # noqa: F811
    with pytest.raises(TokenError) as raised:
        verify(signing.token(now=NOW, header={"alg": ABSENT}), signing)
    assert raised.value.code == "bad_alg"


@pytest.mark.parametrize("kid", [ABSENT, "", 7, None, ["sdlc-test-1"]])
def test_a_missing_or_odd_kid_is_malformed(signing: Signing, kid: Any) -> None:  # noqa: F811
    with pytest.raises(TokenError) as raised:
        verify(signing.token(now=NOW, header={"kid": kid}), signing)
    assert raised.value.code == "malformed"


def test_an_unknown_kid_is_refused(signing: Signing) -> None:  # noqa: F811
    with pytest.raises(TokenError) as raised:
        verify(signing.token(now=NOW, header={"kid": "not-published"}), signing)
    assert raised.value.code == "unknown_kid"


def test_a_token_signed_by_another_key_under_our_kid_is_refused(signing: Signing) -> None:  # noqa: F811
    forged = signing.token(now=NOW, key=Ed25519PrivateKey.generate())
    with pytest.raises(TokenError) as raised:
        verify(forged, signing)
    assert raised.value.code == "bad_signature"


def test_keys_or_urls_carried_by_the_token_are_never_used(signing: Signing) -> None:  # noqa: F811
    attacker = Ed25519PrivateKey.generate()
    other = Signing(key=attacker, kid="attacker-1")
    embedded = {
        "jwk": other.jwks()["keys"][0],
        "jku": "http://evil.test/jwks",
        "x5u": "http://evil.test/x5",
    }
    with pytest.raises(TokenError) as raised:
        verify(other.token(now=NOW, header=embedded), signing)
    assert raised.value.code == "unknown_kid"
    with pytest.raises(TokenError) as raised:
        verify(other.token(now=NOW, header=embedded | {"kid": signing.kid}), signing)
    assert raised.value.code == "bad_signature"


def test_critical_header_extensions_are_refused(signing: Signing) -> None:  # noqa: F811
    with pytest.raises(TokenError) as raised:
        verify(signing.token(now=NOW, header={"crit": ["exp"]}), signing)
    assert raised.value.code == "malformed"


def test_a_published_key_that_is_not_for_signing_eddsa_is_not_used(signing: Signing) -> None:  # noqa: F811
    for change in (
        {"use": "enc"},
        {"alg": "RS256"},
        {"crv": "Ed448"},
        {"kty": "RSA"},
        {"x": "AAAA"},
    ):
        jwks = {"keys": [signing.jwks()["keys"][0] | change]}
        with pytest.raises(TokenError) as raised:
            verify_token(
                signing.token(now=NOW),
                jwks,
                issuer=ISSUER,
                audience=AUDIENCE,
                body=b"",
                max_lifetime=60,
                skew=30,
                now=NOW,
            )
        assert raised.value.code == "unknown_kid", change


def test_a_changed_claim_or_signature_breaks_the_signature(signing: Signing) -> None:  # noqa: F811
    token = signing.token(now=NOW)
    header, claims, signature = token.split(".")
    other = signing.token(now=NOW, claims={"jti": "another"}).split(".")[1]
    flipped = ("A" if signature[0] != "A" else "B") + signature[1:]
    for tampered in (
        f"{header}.{other}.{signature}",
        f"{header}.{claims}.{flipped}",
        f"{header}.{claims}.",
    ):
        with pytest.raises(TokenError) as raised:
            verify(tampered, signing)
        assert raised.value.code == "bad_signature"


@pytest.mark.parametrize(
    "mangle",
    [
        lambda t: t + "=",  # padding on the signature
        lambda t: t + "\n",
        lambda t: t.replace(".", ".=", 1),
        lambda t: t + ".extra",
        lambda t: t.rsplit(".", 1)[0],  # two segments
        lambda t: "x" * 5000,
        lambda t: "",
        lambda t: "...",
        lambda t: "a.b.c",
        lambda t: t.replace(t.split(".")[0], "e30"),  # a header of {}
    ],
    ids=[
        "padding",
        "newline",
        "padding in the middle",
        "fourth segment",
        "two segments",
        "huge",
        "empty",
        "dots",
        "short",
        "empty header",
    ],
)
def test_odd_encodings_are_refused_not_crashed_on(
    signing: Signing,
    mangle: Callable[[str], str],  # noqa: F811
) -> None:
    with pytest.raises(TokenError) as raised:
        verify(mangle(signing.token(now=NOW)), signing)
    assert raised.value.code in {"malformed", "bad_alg"}


def test_a_body_must_be_the_one_signed(signing: Signing) -> None:  # noqa: F811
    token = signing.token(b'{"a":1}', now=NOW)
    verify(token, signing, body=b'{"a":1}')
    for other in (b'{"a":2}', b'{"a":1} ', b"", b'{"a": 1}'):
        with pytest.raises(TokenError) as raised:
            verify(token, signing, body=other)
        assert raised.value.code == "body_mismatch"


# --- the key set ---


def jwks_document(signing: Signing) -> bytes:  # noqa: F811
    return json.dumps(signing.jwks()).encode()


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def source(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    production: bool = False,
    clock: Callable[[], float] | None = None,
    url: str = "https://sdlc.test/.well-known/jwks.json",
    ttl: float = 300,
) -> HttpJwksSource:
    return HttpJwksSource(
        url,
        production=production,
        ttl_seconds=ttl,
        transport=httpx.MockTransport(handler),
        **({"clock": clock} if clock else {}),
    )


async def test_the_key_set_is_fetched_once_and_kept(signing: Signing) -> None:  # noqa: F811
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, content=jwks_document(signing))

    clock = Clock()
    keys = source(handler, clock=clock)
    first = await keys.get()
    assert await keys.get() == first and len(calls) == 1
    clock.now += 299
    await keys.get()
    assert len(calls) == 1
    clock.now += 2
    await keys.get()
    assert len(calls) == 2


async def test_a_fresh_look_for_an_unknown_kid_is_allowed_but_spaced_out(signing: Signing) -> None:  # noqa: F811
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=jwks_document(signing))

    clock = Clock()
    keys = source(handler, clock=clock)
    await keys.get()
    await keys.get(refresh=True)  # too soon after the first fetch
    assert len(calls) == 1
    clock.now += MIN_FORCED_REFRESH_SECONDS
    await keys.get(refresh=True)
    assert len(calls) == 2
    await keys.get(refresh=True)
    assert len(calls) == 2


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(500),
        httpx.Response(404),
        httpx.Response(302, headers={"location": "https://evil.test/jwks.json"}),
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, content=b'["keys"]'),
        httpx.Response(200, content=b'{"keys": "x"}'),
        httpx.Response(200, content=b'{"nokeys": []}'),
        httpx.Response(
            200, content=b'{"keys": [' + b'{"kid":"x"},' * (MAX_JWKS_BYTES // 8) + b"{}]}"
        ),
    ],
    ids=["500", "404", "redirect", "not json", "a list", "keys not a list", "no keys", "too large"],
)
async def test_a_key_set_that_cannot_be_used_is_unavailable(response: httpx.Response) -> None:
    keys = source(lambda request: response)
    with pytest.raises(JwksUnavailableError):
        await keys.get()


async def test_an_unreachable_key_set_is_unavailable() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    with pytest.raises(JwksUnavailableError):
        await source(refuse).get()


async def test_production_fetches_https_only(signing: Signing) -> None:  # noqa: F811
    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=jwks_document(signing))

    with pytest.raises(JwksUnavailableError):
        await source(ok, production=True, url="http://sdlc-api:8000/.well-known/jwks.json").get()
    assert await source(ok, production=True).get() == signing.jwks()
    assert (
        await source(ok, url="http://sdlc-api:8000/.well-known/jwks.json").get() == signing.jwks()
    )
    for url in ("file:///etc/passwd", "ftp://sdlc.test/jwks", "gopher://sdlc.test/"):
        with pytest.raises(JwksUnavailableError):
            await source(ok, url=url).get()


# --- a request ---


async def test_a_signed_get_reaches_the_route(sdlc: SdlcClient) -> None:  # noqa: F811
    response = await sdlc.context("INC-NOT-THERE")
    assert response.status_code == 404 and code_of(response) == "not_found"


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"authorization": ""},
        {"authorization": "Bearer"},
        {"authorization": "Bearer "},
        {"authorization": "Basic dXNlcjpwYXNz"},
        {"authorization": "Bearer not-a-token"},
        {"authorization": "bearer a.b.c"},
        {"authorization": "Token abc"},
    ],
)
async def test_a_call_without_a_usable_token_is_401(
    sdlc: SdlcClient,
    headers: dict[str, str],  # noqa: F811
) -> None:
    response = await sdlc.call("GET", EMPTY_CONTEXT, headers=headers, sign=False)
    assert response.status_code == 401
    assert code_of(response) == "malformed"


async def test_a_console_session_is_not_a_token(sdlc: SdlcClient) -> None:  # noqa: F811
    response = await sdlc.call(
        "GET", EMPTY_CONTEXT, headers={"cookie": "aegis_session=abc"}, sign=False
    )
    assert response.status_code == 401


@pytest.mark.parametrize(
    ("make", "code"),
    [
        (lambda s, body: s.token(body, now=time.time() - 3600), "expired"),
        (lambda s, body: s.token(body, now=time.time() + 3600), "not_yet_valid"),
        (
            lambda s, body: s.token(body, claims={"exp": int(time.time()) + 3600}),
            "lifetime_too_long",
        ),
        (lambda s, body: s.token(body, claims={"iss": "aegis"}), "wrong_issuer"),
        (lambda s, body: s.token(body, claims={"aud": "aegis-sdlc"}), "wrong_audience"),
        (lambda s, body: s.token(body, header={"alg": "none"}), "bad_alg"),
        (lambda s, body: s.unsigned_token(body), "bad_alg"),
        (lambda s, body: s.hmac_token(body), "bad_alg"),
        (lambda s, body: s.token(body, header={"kid": "ghost"}), "unknown_kid"),
        (lambda s, body: s.token(body, key=Ed25519PrivateKey.generate()), "bad_signature"),
        (lambda s, body: s.token(b"another body"), "body_mismatch"),
    ],
    ids=[
        "expired",
        "early",
        "long lived",
        "wrong issuer",
        "wrong audience",
        "alg none",
        "unsigned",
        "hs256 with the public key",
        "unknown kid",
        "forged signature",
        "signed for another body",
    ],
)
async def test_a_bad_token_is_401_with_the_failed_check_as_the_code(
    sdlc: SdlcClient,
    make: Callable[[Signing, bytes], str],
    code: str,  # noqa: F811
) -> None:
    response = await sdlc.context("INC-NOT-THERE", token=make(sdlc.signing, b""))
    assert response.status_code == 401 and code_of(response) == code
    assert response.json()["error"]["message"] == "Authentication failed"


async def test_a_token_replayed_is_refused_the_second_time(sdlc: SdlcClient) -> None:  # noqa: F811
    token = sdlc.signing.token(b"")
    assert (await sdlc.context("INC-NOT-THERE", token=token)).status_code == 404  # let through
    again = await sdlc.context("INC-NOT-THERE", token=token)
    assert again.status_code == 401 and code_of(again) == "replayed"


async def test_two_requests_racing_with_one_token_let_only_one_through(sdlc: SdlcClient) -> None:  # noqa: F811
    token = sdlc.signing.token(b"")
    results = await asyncio.gather(*(sdlc.context("INC-NOT-THERE", token=token) for _ in range(8)))
    assert sorted(r.status_code for r in results) == [401] * 7 + [404]


async def test_a_refused_token_does_not_use_up_its_jti(sdlc: SdlcClient) -> None:  # noqa: F811
    token = sdlc.signing.token(b"", claims={"jti": "kept-for-later"})
    forged = sdlc.signing.token(
        b"", claims={"jti": "kept-for-later"}, key=Ed25519PrivateKey.generate()
    )
    assert code_of(await sdlc.context("INC-NOT-THERE", token=forged)) == "bad_signature"
    assert (await sdlc.context("INC-NOT-THERE", token=token)).status_code == 404


async def test_the_jti_is_kept_in_redis_until_the_token_cannot_verify(
    sdlc: SdlcClient,
    redis_client: Redis,  # noqa: F811
) -> None:
    token = sdlc.signing.token(b"", claims={"jti": "watch-me"})
    await sdlc.context("INC-NOT-THERE", token=token)
    ttl = await redis_client.ttl("sdlc:jti:watch-me")
    assert 60 <= ttl <= 60 + settings.sdlc_inbound_skew_seconds + 2


async def test_a_body_changed_after_signing_is_refused(sdlc: SdlcClient) -> None:  # noqa: F811
    from tests.sdlc_helpers import llm_body

    signed = json.dumps(llm_body()).encode()
    tampered = json.dumps(llm_body(timeout_seconds=299)).encode()
    response = await sdlc.call(
        "POST",
        "/api/v1/internal/llm/sdlc_coder/complete",
        raw=tampered,
        token=sdlc.signing.token(signed),
    )
    assert response.status_code == 401 and code_of(response) == "body_mismatch"
    # a body added to a request signed for none
    response = await sdlc.call(
        "POST",
        "/api/v1/internal/llm/sdlc_coder/complete",
        raw=tampered,
        token=sdlc.signing.token(b""),
    )
    assert code_of(response) == "body_mismatch"


async def test_a_body_over_the_limit_is_refused_before_the_token_is_read(
    sdlc: SdlcClient,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(settings, "sdlc_inbound_max_body_bytes", 2048)
    big = b'{"x": "' + b"a" * 4096 + b'"}'
    # even with a bad token: the size is checked first, so nothing large is hashed or parsed
    response = await sdlc.call(
        "POST", "/api/v1/internal/llm/sdlc_coder/complete", raw=big, token="x.y.z"
    )
    assert response.status_code == 413 and code_of(response) == "body_too_large"


async def test_a_body_without_a_length_is_cut_off_at_the_limit(
    sdlc: SdlcClient,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    monkeypatch.setattr(settings, "sdlc_inbound_max_body_bytes", 2048)

    async def chunks() -> AsyncGenerator[bytes, None]:
        for _ in range(100):
            yield b"a" * 100

    response = await sdlc.http.post(
        "/api/v1/internal/llm/sdlc_coder/complete",
        content=chunks(),
        headers={"authorization": f"Bearer {sdlc.signing.token(b'')}"},
    )
    assert response.status_code == 413 and code_of(response) == "body_too_large"


async def test_a_body_at_the_limit_is_read(
    sdlc: SdlcClient,
    monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    from tests.sdlc_helpers import llm_body

    body = json.dumps(llm_body()).encode()
    monkeypatch.setattr(settings, "sdlc_inbound_max_body_bytes", len(body))
    response = await sdlc.call("POST", "/api/v1/internal/llm/sdlc_coder/complete", raw=body)
    assert response.status_code != 413 and response.status_code != 401


async def test_a_key_set_that_cannot_be_fetched_is_503_not_401(
    sdlc: SdlcClient,
    jwks_source: StaticJwksSource,  # noqa: F811
) -> None:
    jwks_source.fail = True
    response = await sdlc.context("INC-NOT-THERE")
    assert response.status_code == 503 and code_of(response) == "jwks_unavailable"


async def test_a_rotated_key_is_picked_up_with_one_fresh_fetch(
    sdlc: SdlcClient,
    jwks_source: StaticJwksSource,  # noqa: F811
) -> None:
    rotated = Signing(kid="sdlc-test-2")
    jwks_source.document = {"keys": [*sdlc.signing.jwks()["keys"], *rotated.jwks()["keys"]]}
    response = await sdlc.context("INC-NOT-THERE", token=rotated.token(b""))
    assert response.status_code == 404
    # a kid that really is unknown asks for a fresh set once, then is refused
    ghost = await sdlc.context("INC-NOT-THERE", token=Signing(kid="ghost").token(b""))
    assert code_of(ghost) == "unknown_kid" and jwks_source.refreshes == 1


async def test_a_replay_store_that_is_down_is_503_and_nothing_is_let_through(
    sdlc: SdlcClient,  # noqa: F811
) -> None:
    from app.main import app

    app.dependency_overrides[get_replay_store] = lambda: BrokenReplayStore()
    response = await sdlc.context("INC-NOT-THERE")
    assert response.status_code == 503 and code_of(response) == "store_unavailable"


async def test_the_events_dependency_lets_a_retried_delivery_through(
    redis_client: Redis,
    signing: Signing,
    jwks_source: StaticJwksSource,  # noqa: F811
) -> None:
    """An event's `jti` is its `event_id`, and a retry carries the same one: the events
    dependency checks everything but does not use the `jti` up, and hands it to the receiver to
    dedupe on. The ordinary dependency refuses the same token the second time."""
    mini = FastAPI()
    register_error_handlers(mini)

    @mini.post("/event")
    async def event(call: SdlcEventRequest) -> dict[str, str]:
        return {"jti": call.claims.jti, "body": call.body.decode()}

    @mini.post("/once")
    async def once(call: SdlcRequest) -> dict[str, str]:
        return {"jti": call.claims.jti}

    def verifier() -> SdlcTokenVerifier:
        return SdlcTokenVerifier(
            source=jwks_source,
            replay=RedisReplayStore(redis_client),
            issuer=ISSUER,
            audience=AUDIENCE,
            skew=30,
            max_lifetime=60,
            max_body_bytes=4096,
        )

    mini.dependency_overrides[get_sdlc_verifier] = verifier
    body = b'{"event_id": "01J0000000000000000000000A"}'
    token = signing.token(body, claims={"jti": "01J0000000000000000000000A"})
    async with AsyncClient(transport=ASGITransport(app=mini), base_url="http://test") as http:
        headers = {"authorization": f"Bearer {token}"}
        for _ in range(3):
            response = await http.post("/event", content=body, headers=headers)
            assert (
                response.status_code == 200
                and response.json()["jti"] == "01J0000000000000000000000A"
            )
        # it still checks the token and the body
        forged = signing.token(body, key=Ed25519PrivateKey.generate())
        assert (
            await http.post("/event", content=body, headers={"authorization": f"Bearer {forged}"})
        ).status_code == 401
        assert (await http.post("/event", content=b"{}", headers=headers)).status_code == 401
        # the ordinary one uses it up
        once_token = signing.token(b"")
        once_headers = {"authorization": f"Bearer {once_token}"}
        assert (await http.post("/once", headers=once_headers)).status_code == 200
        assert (await http.post("/once", headers=once_headers)).status_code == 401


def test_the_routes_take_no_body_parameter() -> None:
    """FastAPI reads a declared body before any dependency runs, which would defeat the size
    limit. The routes take the verified bytes from the call instead."""
    for route in sdlc_api.router.routes:
        assert getattr(route, "body_field", None) is None, route
