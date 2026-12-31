"""GitHub App auth and REST client (story 08b), against a mocked GitHub: no network."""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.github_api import (
    TOKEN_PERMISSIONS,
    AppCredentials,
    GitHubApi,
    GitHubError,
    GitHubRateLimited,
)
from aegis_sdlc.integrations.code_hosts.port import PublishRefused

NOW = 1_800_000_000.0
SECRET_TOKEN = "ghs_SUPERSECRETTOKENVALUE0123456789"
Handler = Callable[[httpx.Request], httpx.Response]


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pem(key: rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey) -> bytes:
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )


@pytest.fixture(scope="module")
def rsa_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def key_file(tmp_path: Path, rsa_key: rsa.RSAPrivateKey) -> Path:
    path = tmp_path / "app.pem"
    path.write_bytes(_pem(rsa_key))
    return path


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        app_env="test",
        aegis_base_url="http://aegis.test",
        github_rate_limit_max_wait_seconds=30,
    )


def _api(
    settings: Settings, key_file: Path, clock: Clock, handler: Handler, sleeps: list[float] | None = None
) -> GitHubApi:
    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return GitHubApi(
        settings,
        AppCredentials(12345, key_file, clock),
        transport=httpx.MockTransport(handler),
        sleep=sleep,
    )


def _token_response(
    *,
    expires: float = NOW + 3600,
    permissions: dict[str, str] | None = None,
    repositories: list[str] | None = None,
) -> dict[str, object]:
    return {
        "token": SECRET_TOKEN,
        "expires_at": _iso(expires),
        "permissions": permissions if permissions is not None else dict(TOKEN_PERMISSIONS),
        "repositories": [{"name": n} for n in (repositories if repositories is not None else ["repo"])],
    }


def _github(token: dict[str, object], other: Handler, calls: list[httpx.Request] | None = None) -> Handler:
    """A mock GitHub: installation lookup, token endpoint, and `other` for everything else."""

    def handle(request: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(request)
        if request.url.path.endswith("/installation"):
            return httpx.Response(200, json={"id": 77})
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json=token)
        return other(request)

    return handle


def _protected(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"protected": True})


def _decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def test_app_jwt_is_rs256_with_short_claims_and_a_valid_signature(
    key_file: Path, rsa_key: rsa.RSAPrivateKey, clock: Clock
) -> None:
    jwt = AppCredentials(12345, key_file, clock).app_jwt()

    header, claims, signature = jwt.split(".")
    assert json.loads(_decode(header)) == {"alg": "RS256", "typ": "JWT"}
    body = json.loads(_decode(claims))
    assert body["iss"] == "12345"
    assert body["exp"] - body["iat"] <= 600
    assert body["iat"] <= NOW < body["exp"]
    rsa_key.public_key().verify(
        _decode(signature), f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256()
    )


def test_a_non_rsa_or_oversized_key_file_is_refused(tmp_path: Path, clock: Clock) -> None:
    path = tmp_path / "ec.pem"
    path.write_bytes(_pem(ec.generate_private_key(ec.SECP256R1())))
    with pytest.raises(ValueError, match="RSA"):
        AppCredentials(1, path, clock).app_jwt()
    big = tmp_path / "big.pem"
    big.write_bytes(b"x" * 20_000)
    with pytest.raises(ValueError, match="too large"):
        AppCredentials(1, big, clock).app_jwt()


async def test_token_request_is_scoped_to_one_repository_with_exact_permissions(
    settings: Settings, key_file: Path, clock: Clock
) -> None:
    calls: list[httpx.Request] = []
    api = _api(settings, key_file, clock, _github(_token_response(), _protected, calls))

    token = await api.installation_token("o", "repo")

    assert token == SECRET_TOKEN
    request = next(c for c in calls if c.url.path.endswith("/access_tokens"))
    assert json.loads(request.content) == {
        "repositories": ["repo"],
        "permissions": {
            "contents": "write",
            "pull_requests": "write",
            "checks": "read",
            "statuses": "read",
            "metadata": "read",
        },
    }
    # authenticated with the app JWT (three dot-separated parts), not with an installation token
    assert request.headers["authorization"].count(".") == 2


@pytest.mark.parametrize(
    "token",
    [
        _token_response(repositories=["repo", "other"]),
        _token_response(permissions={**TOKEN_PERMISSIONS, "administration": "read"}),
        _token_response(permissions={**TOKEN_PERMISSIONS, "checks": "write"}),
        _token_response(permissions={**TOKEN_PERMISSIONS, "contents": "admin"}),
        _token_response(expires=NOW + 7200),
        {**_token_response(), "expires_at": "not a time"},
    ],
    ids=["two-repos", "extra-permission", "wider-level", "admin", "two-hours", "bad-expiry"],
)
async def test_a_token_wider_than_requested_is_refused_and_not_cached(
    settings: Settings, key_file: Path, clock: Clock, token: dict[str, object]
) -> None:
    api = _api(settings, key_file, clock, _github(token, _protected))

    with pytest.raises(PublishRefused) as raised:
        await api.installation_token("o", "repo")

    assert SECRET_TOKEN not in str(raised.value)
    assert api.credentials.cached_token("o", "repo") is None


async def test_a_narrower_token_is_accepted(settings: Settings, key_file: Path, clock: Clock) -> None:
    narrow = _token_response(permissions={"contents": "write", "metadata": "read", "checks": "read"})
    api = _api(settings, key_file, clock, _github(narrow, _protected))

    assert await api.installation_token("o", "repo") == SECRET_TOKEN


async def test_the_token_is_cached_and_renewed_five_minutes_early(
    settings: Settings, key_file: Path, clock: Clock
) -> None:
    calls: list[httpx.Request] = []
    api = _api(settings, key_file, clock, _github(_token_response(), _protected, calls))

    def token_calls() -> int:
        return sum(1 for c in calls if c.url.path.endswith("/access_tokens"))

    await api.installation_token("o", "repo")
    await api.installation_token("O", "REPO")  # the cache key ignores case
    assert token_calls() == 1

    clock.now = NOW + 3600 - 301  # still more than five minutes left
    await api.installation_token("o", "repo")
    assert token_calls() == 1

    clock.now = NOW + 3600 - 299  # inside the renewal window
    await api.installation_token("o", "repo")
    assert token_calls() == 2


async def test_app_not_installed_is_a_refusal(settings: Settings, key_file: Path, clock: Clock) -> None:
    api = _api(settings, key_file, clock, lambda r: httpx.Response(404, json={"message": "Not Found"}))

    with pytest.raises(PublishRefused):
        await api.installation_token("o", "repo")


async def test_the_token_never_reaches_logs_or_error_messages(
    settings: Settings, key_file: Path, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    api = _api(
        settings,
        key_file,
        clock,
        _github(_token_response(), lambda r: httpx.Response(500, json={"message": "boom"})),
    )

    with pytest.raises(GitHubError) as raised:
        await api.get_pull("o", "repo", 3)

    assert SECRET_TOKEN not in str(raised.value)
    assert SECRET_TOKEN not in caplog.text
    assert "Bearer" not in caplog.text
    assert api.credentials.app_jwt() not in caplog.text


async def test_a_revoked_token_is_forgotten_on_401(settings: Settings, key_file: Path, clock: Clock) -> None:
    api = _api(
        settings,
        key_file,
        clock,
        _github(_token_response(), lambda r: httpx.Response(401, json={"message": "Bad credentials"})),
    )

    with pytest.raises(GitHubError):
        await api.get_pull("o", "repo", 3)

    assert api.credentials.cached_token("o", "repo") is None


def _limited(headers: dict[str, str], status: int, *, recover: bool) -> tuple[Handler, list[int]]:
    seen: list[int] = []

    def other(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        if len(seen) == 1 or not recover:
            return httpx.Response(status, headers=headers, json={"message": "rate limit"})
        return httpx.Response(200, json={"protected": True})

    return _github(_token_response(), other), seen


async def test_a_short_retry_after_is_waited_out(settings: Settings, key_file: Path, clock: Clock) -> None:
    handler, seen = _limited({"Retry-After": "7"}, 429, recover=True)
    sleeps: list[float] = []
    api = _api(settings, key_file, clock, handler, sleeps)

    assert await api.branch_is_protected("o", "repo", "main") is True
    assert sleeps == [7.0]
    assert len(seen) == 2


async def test_a_long_retry_after_raises_rate_limited(
    settings: Settings, key_file: Path, clock: Clock
) -> None:
    handler, _ = _limited({"Retry-After": "600"}, 429, recover=True)
    sleeps: list[float] = []
    api = _api(settings, key_file, clock, handler, sleeps)

    with pytest.raises(GitHubRateLimited) as raised:
        await api.branch_is_protected("o", "repo", "main")

    assert raised.value.retry_after == 600.0
    assert sleeps == []


async def test_primary_limit_uses_the_reset_header(settings: Settings, key_file: Path, clock: Clock) -> None:
    handler, _ = _limited(
        {"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(int(NOW) + 10)}, 403, recover=True
    )
    sleeps: list[float] = []
    api = _api(settings, key_file, clock, handler, sleeps)

    assert await api.branch_is_protected("o", "repo", "main") is True
    assert sleeps == [10.0]


async def test_a_limit_that_never_lifts_gives_up_after_two_waits(
    settings: Settings, key_file: Path, clock: Clock
) -> None:
    handler, seen = _limited({"Retry-After": "1"}, 429, recover=False)
    sleeps: list[float] = []
    api = _api(settings, key_file, clock, handler, sleeps)

    with pytest.raises(GitHubRateLimited):
        await api.branch_is_protected("o", "repo", "main")

    assert len(seen) == 3
    assert len(sleeps) == 2


async def test_a_plain_403_is_not_a_rate_limit(settings: Settings, key_file: Path, clock: Clock) -> None:
    api = _api(
        settings,
        key_file,
        clock,
        _github(
            _token_response(), lambda r: httpx.Response(403, json={"message": "Resource not accessible"})
        ),
    )

    with pytest.raises(GitHubError) as raised:
        await api.branch_is_protected("o", "repo", "main")

    assert not isinstance(raised.value, GitHubRateLimited)
    assert raised.value.status == 403


async def test_get_is_retried_on_5xx_but_post_is_not(
    settings: Settings, key_file: Path, clock: Clock
) -> None:
    methods: list[str] = []

    def other(request: httpx.Request) -> httpx.Response:
        methods.append(request.method)
        return httpx.Response(502, json={"message": "bad gateway"})

    api = _api(settings, key_file, clock, _github(_token_response(), other))
    with pytest.raises(GitHubError):
        await api.get_pull("o", "repo", 1)
    with pytest.raises(GitHubError):
        await api.comment("o", "repo", 1, "hi")

    assert methods == ["GET", "GET", "GET", "POST"]


async def test_ci_evidence_reads_runs_suites_and_statuses_of_the_given_sha(
    settings: Settings, key_file: Path, clock: Clock
) -> None:
    sha = "a" * 40
    paths: list[str] = []

    def other(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/check-runs"):
            return httpx.Response(
                200, json={"check_runs": [{"name": "t", "status": "completed", "conclusion": "success"}]}
            )
        if request.url.path.endswith("/check-suites"):
            return httpx.Response(
                200, json={"check_suites": [{"app": None, "status": "queued", "conclusion": None}]}
            )
        return httpx.Response(200, json={"statuses": [{"context": "ci", "state": "success"}]})

    api = _api(settings, key_file, clock, _github(_token_response(), other))
    evidence = await api.ci_evidence("o", "repo", sha)

    assert len(paths) == 3
    assert all(f"/commits/{sha}/" in p for p in paths)
    assert [r.name for r in evidence.check_runs] == ["t"]
    assert evidence.suites[0].app == ""
    assert evidence.statuses[0].state == "success"


async def test_pull_info_is_parsed(settings: Settings, key_file: Path, clock: Clock) -> None:
    body = {
        "number": 4,
        "html_url": "https://github.com/o/repo/pull/4",
        "state": "closed",
        "merged_at": _iso(NOW),
        "merged_by": {"login": "alice"},
        "head": {"sha": "b" * 40, "ref": "aegis/x", "repo": {"full_name": "o/repo"}},
        "base": {"ref": "main"},
    }
    api = _api(
        settings, key_file, clock, _github(_token_response(), lambda r: httpx.Response(200, json=body))
    )

    pull = await api.get_pull("o", "repo", 4)

    assert (pull.merged, pull.merged_by, pull.head_repo, pull.base_ref) == (True, "alice", "o/repo", "main")
