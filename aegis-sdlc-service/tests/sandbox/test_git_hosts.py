"""GitLab sources and pushes: the URL rules, the git user, the askpass script, and the token for a GitLab clone."""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.provider import CodeHosts
from aegis_sdlc.integrations.code_hosts.token_sandbox import TokenedSandbox
from aegis_sdlc.sandbox.models import FixtureSource, GitSource, PushRequest, git_username
from aegis_sdlc.sandbox.service import _git_env

ASKPASS = Path(__file__).resolve().parents[2] / "images" / "workspace" / "aegis-git-askpass"
SHA = "a" * 40


@pytest.fixture(autouse=True)
def _gitlab_com_is_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SDLC_SANDBOX_GIT_HOSTS", "gitlab.com")


def test_no_host_is_allowed_until_it_is_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SDLC_SANDBOX_GIT_HOSTS")
    with pytest.raises(ValidationError):
        GitSource(url="https://gitlab.com/acme/shop", ref="main")


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.com/acme/shop",
        "https://gitlab.com/acme/shop.git",
        "https://gitlab.com/group/sub/deep/shop",
        "https://GitLab.com/acme/shop",
    ],
)
def test_gitlab_dot_com_urls_are_accepted(url: str) -> None:
    assert GitSource(url=url, ref="main").url == url


@pytest.mark.parametrize(
    "url",
    [
        "https://gitlab.com/shop",
        "http://gitlab.com/acme/shop",
        "https://user:pw@gitlab.com/acme/shop",
        "https://gitlab.com@evil.test/acme/shop",
        "https://gitlab.com.evil.test/acme/shop",
        "https://gitlab.com/acme/../shop",
        "https://gitlab.com/acme/shop?x=1",
        "https://git.unlisted.test/acme/shop",
        "git@gitlab.com:acme/shop.git",
    ],
)
def test_other_urls_are_refused(url: str) -> None:
    with pytest.raises(ValidationError):
        GitSource(url=url, ref="main")


def test_a_self_managed_host_must_be_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    url = "https://git.example.test/team/shop"
    with pytest.raises(ValidationError):
        GitSource(url=url, ref="main")
    monkeypatch.setenv("SDLC_SANDBOX_GIT_HOSTS", "gitlab.com, git.example.test, other.test:8443")
    assert GitSource(url=url, ref="main").url == url
    assert GitSource(url="https://other.test:8443/a/b", ref="main")
    with pytest.raises(ValidationError):
        GitSource(url="https://git.example.test.evil.test/team/shop", ref="main")


def test_github_urls_keep_their_strict_shape() -> None:
    with pytest.raises(ValidationError):
        GitSource(url="https://github.com/acme/shop/extra", ref="main")


def test_a_push_to_gitlab_is_accepted_like_a_clone() -> None:
    request = PushRequest(
        url="https://gitlab.com/acme/shop",
        branch="aegis/inc-1",
        base_commit=SHA,
        paths=["a.py"],
        message="m",
        author_name="a",
        author_email="a@example.test",
        token="glpat-x",
    )
    assert request.url == "https://gitlab.com/acme/shop"


def test_the_git_user_is_oauth2_for_gitlab_and_the_default_for_github() -> None:
    assert git_username("https://github.com/acme/shop") is None
    assert git_username("https://gitlab.com/acme/shop") == "oauth2"
    assert _git_env("tok", "https://github.com/acme/shop") == {
        "GIT_ASKPASS": "/usr/local/bin/aegis-git-askpass",
        "AEGIS_GIT_TOKEN": "tok",
    }
    assert _git_env("tok", "https://gitlab.com/acme/shop")["AEGIS_GIT_USER"] == "oauth2"


@pytest.mark.skipif(shutil.which("sh") is None, reason="no sh")
@pytest.mark.parametrize(("user", "expected"), [(None, "x-access-token"), ("oauth2", "oauth2")])
def test_the_askpass_script_answers_the_username_and_the_token(user: str | None, expected: str) -> None:
    sh = shutil.which("sh")
    assert sh is not None
    env = {"AEGIS_GIT_TOKEN": "the-token"}
    if user:
        env["AEGIS_GIT_USER"] = user

    def ask(prompt: str) -> str:
        done = subprocess.run(  # noqa: S603
            [sh, ASKPASS.as_posix(), prompt], env=env, capture_output=True, text=True, check=True
        )
        return done.stdout.strip()

    assert ask("Username for 'https://x': ") == expected
    assert ask("Password for 'https://x': ") == "the-token"


class _Inner:
    def __init__(self) -> None:
        self.sources: list[GitSource | FixtureSource] = []

    async def fetch(self, workspace_id: uuid.UUID, source: GitSource | FixtureSource) -> object:
        self.sources.append(source)
        return object()


def _hosts(token: str | None = "glpat-global") -> CodeHosts:  # noqa: S107
    settings = Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        signing_key_file=Path("k.pem"),
        app_env="test",
        aegis_base_url="http://aegis.test",
        gitlab_token=SecretStr(token) if token else None,
    )
    return CodeHosts(settings, None, environ={"SDLC_GITLAB_TOKEN_TEAM_SUB_SHOP": "glpat-own"})


async def test_a_gitlab_clone_gets_the_token_of_its_repository() -> None:
    inner = _Inner()
    sandbox = TokenedSandbox(inner, None, _hosts())  # type: ignore[arg-type]
    await sandbox.fetch(uuid.uuid4(), GitSource(url="https://gitlab.com/team/sub/shop", ref="main"))
    await sandbox.fetch(uuid.uuid4(), GitSource(url="https://gitlab.com/acme/other", ref="main"))
    tokens = [s.token for s in inner.sources if isinstance(s, GitSource)]
    assert tokens == ["glpat-own", "glpat-global"]


async def test_a_gitlab_clone_without_a_token_or_hosts_stays_token_less() -> None:
    inner = _Inner()
    source = GitSource(url="https://gitlab.com/acme/shop", ref="main")
    await TokenedSandbox(inner, None, _hosts(None)).fetch(uuid.uuid4(), source)  # type: ignore[arg-type]
    await TokenedSandbox(inner, None).fetch(uuid.uuid4(), source)  # type: ignore[arg-type]
    assert [s.token for s in inner.sources if isinstance(s, GitSource)] == [None, None]
