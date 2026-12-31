"""Red team repros against the 08b GitHub adapter. Each asserts the SAFE behaviour and is xfail(strict) while the bug exists."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts import github_api as gh
from aegis_sdlc.integrations.code_hosts.github_api import AppCredentials, GitHubApi
from aegis_sdlc.integrations.code_hosts.port import PublishRefused

NOW = datetime(2026, 11, 4, 12, 0, tzinfo=UTC).timestamp()


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _api(tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response]) -> GitHubApi:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = tmp_path / "k.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        app_env="test",
        aegis_base_url="http://aegis.test",
    )

    async def sleep(_: float) -> None:
        return None

    return GitHubApi(
        settings, AppCredentials(1, path, lambda: NOW), transport=httpx.MockTransport(handler), sleep=sleep
    )


@pytest.mark.asyncio
async def test_more_than_100_check_runs_do_not_hide_a_failure(tmp_path: Path) -> None:
    """GitHub returns 100 of 150 runs per page; a failed run on page 2 must not let CI read green."""
    from aegis_sdlc.integrations.code_hosts import ci

    def handler(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p.endswith("/installation"):
            return httpx.Response(200, json={"id": 7})
        if p.endswith("/access_tokens"):
            return httpx.Response(
                201,
                json={
                    "token": "t",
                    "expires_at": _iso(NOW + 3000),
                    "permissions": dict(gh.TOKEN_PERMISSIONS),
                    "repositories": [{"name": "repo"}],
                },
            )
        if p.endswith("/check-runs"):
            page = int(request.url.params.get("page", "1"))
            if page == 1:
                runs = [{"name": f"j{i}", "status": "completed", "conclusion": "success"} for i in range(100)]
            else:
                runs = [{"name": "evil", "status": "completed", "conclusion": "failure"}] * 50
            return httpx.Response(200, json={"total_count": 150, "check_runs": runs})
        return httpx.Response(200, json={"total_count": 0, "check_suites": [], "statuses": []})

    api = _api(tmp_path, handler)
    verdict = ci.summarize(await api.ci_evidence("o", "repo", "a" * 40)).verdict
    assert verdict == "red"


def test_token_without_repository_list_is_not_accepted_as_narrow() -> None:
    """A response that names no repositories (so scope cannot be checked) and no permissions must be refused."""
    data = {"token": "t", "expires_at": _iso(NOW + 3000), "repository_selection": "all"}
    with pytest.raises(PublishRefused):
        gh._checked_token(data, "repo", NOW)
