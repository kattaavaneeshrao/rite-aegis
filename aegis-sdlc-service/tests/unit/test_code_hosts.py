"""The provider choice per repository: adapters, routing, the poller's reader, the CLI flags, the migration chain."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner

from aegis_sdlc import cli
from aegis_sdlc.core.config import Settings
from aegis_sdlc.db import migrate
from aegis_sdlc.integrations.code_hosts import provider as provider_module
from aegis_sdlc.integrations.code_hosts import sync
from aegis_sdlc.integrations.code_hosts.github import GitHubMergeRequests
from aegis_sdlc.integrations.code_hosts.github_api import CiEvidence, GitHubError, PullInfo
from aegis_sdlc.integrations.code_hosts.gitlab import GitLabMergeRequests
from aegis_sdlc.integrations.code_hosts.gitlab_api import GitLabApi
from aegis_sdlc.integrations.code_hosts.port import MergeRequestSpec, PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import (
    CodeHosts,
    GitHubCodeHost,
    RoutingMergeRequests,
    resolve_reader,
)
from aegis_sdlc.models.tables import Repository
from aegis_sdlc.pipeline.outcomes import PrMerged
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.services import repo_registry

runner = CliRunner()


def _settings(**extra: object) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        signing_key_file=Path("k.pem"),
        app_env="test",
        aegis_base_url="http://aegis.test",
        gitlab_token=SecretStr("glpat-X0123456789"),
        **{"code_host_urls": "https://git.example.test", **extra},  # type: ignore[arg-type]
    )


def _pull(**extra: Any) -> PullInfo:
    fields: dict[str, Any] = {
        "number": 4,
        "url": "u",
        "state": "closed",
        "merged": True,
        "merged_by": "alice",
        "head_sha": "a" * 40,
        "head_ref": "aegis/x",
        "head_repo": None,
        "base_ref": "main",
        "draft": False,
        "merge_commit_sha": "b" * 40,
    }
    return PullInfo(**{**fields, **extra})


class FakeGitHub:
    """Stands in for `GitHubApi`: records what the adapter delegates."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.label_error = False

    async def installation_token(self, owner: str, repo: str) -> str:
        self.calls.append(f"token {owner}/{repo}")
        return "ghs_TOKEN"

    async def create_pull(self, owner: str, repo: str, **kwargs: Any) -> PullInfo:
        self.calls.append(f"create draft={kwargs['draft']}")
        return _pull(merged=False, state="open")

    async def add_labels(self, owner: str, repo: str, number: int, labels: tuple[str, ...]) -> None:
        self.calls.append(f"labels {labels}")
        if self.label_error:
            raise GitHubError(422, "no such label")

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo:
        self.calls.append("get")
        return _pull()

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence:
        return CiEvidence()

    async def aclose(self) -> None:
        self.calls.append("close")


# ---- adapters and selection --------------------------------------------------------------------


async def test_the_github_adapter_delegates_and_hands_out_a_one_repository_token() -> None:
    api = FakeGitHub()
    host = GitHubCodeHost(api)  # type: ignore[arg-type]
    creds = await host.clone_credentials("acme", "shop")
    assert (creds.url, creds.username, creds.token) == (
        "https://github.com/acme/shop",
        "x-access-token",
        "ghs_TOKEN",
    )
    pull = await host.create_pull(
        "acme", "shop", title="t", body="b", head="h", base="main", draft=True, labels=("l",)
    )
    assert pull.number == 4
    assert api.calls == ["token acme/shop", "create draft=True", "labels ('l',)"]


async def test_a_label_that_cannot_be_set_does_not_fail_the_github_adapter() -> None:
    api = FakeGitHub()
    api.label_error = True
    host = GitHubCodeHost(api)  # type: ignore[arg-type]
    pull = await host.create_pull("acme", "shop", title="t", body="b", head="h", base="main", draft=False)
    assert pull.number == 4


def test_each_provider_gets_its_own_reader() -> None:
    github = FakeGitHub()
    hosts = CodeHosts(_settings(), github)  # type: ignore[arg-type]
    gh = hosts.reader("github", None)
    assert isinstance(gh, GitHubCodeHost)
    gl = hosts.reader("gitlab", "https://git.example.test")
    other = hosts.reader("gitlab", "https://gitlab.com")
    assert isinstance(gl, GitLabApi) and gl.host_url == "https://git.example.test"
    assert isinstance(other, GitLabApi) and other is not gl
    assert hosts.reader("gitlab", "https://git.example.test") is gl
    # no host URL means gitlab.com; an unusable one or an unknown provider has no reader
    default = hosts.reader("gitlab", None)
    assert isinstance(default, GitLabApi) and default.host_url == "https://gitlab.com"
    assert hosts.reader("gitlab", "ftp://x") is None
    assert hosts.reader("svn", None) is None


def test_github_without_the_app_has_no_reader_but_gitlab_still_has_one() -> None:
    hosts = CodeHosts(_settings(), None)
    assert hosts.reader("github", None) is None
    assert hosts.reader("gitlab", None) is not None


def test_a_single_client_is_its_own_reader() -> None:
    github = FakeGitHub()
    assert resolve_reader(github, "gitlab", None) is github
    hosts = CodeHosts(_settings(), None)
    assert resolve_reader(hosts, "github", None) is None


async def test_closing_closes_every_client() -> None:
    github = FakeGitHub()
    hosts = CodeHosts(_settings(), github)  # type: ignore[arg-type]
    hosts.gitlab("https://git.example.test")
    await hosts.aclose()
    assert github.calls == ["close"]


# ---- the publisher's routing -------------------------------------------------------------------


def _routing(hosts: CodeHosts) -> RoutingMergeRequests:
    return RoutingMergeRequests(_settings(), hosts, object(), object())  # type: ignore[arg-type]


def _provider_of(monkeypatch: pytest.MonkeyPatch, provider: str, host_url: str | None) -> None:
    async def lookup(factory: object, work_item_id: uuid.UUID) -> tuple[str, str | None]:
        return provider, host_url

    monkeypatch.setattr(provider_module, "repository_of_work_item", lookup)


async def test_the_publisher_uses_the_host_of_the_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    hosts = CodeHosts(_settings(), FakeGitHub())  # type: ignore[arg-type]
    routing = _routing(hosts)
    _provider_of(monkeypatch, "github", None)
    assert isinstance(await routing.host_for(uuid.uuid4()), GitHubMergeRequests)
    _provider_of(monkeypatch, "gitlab", "https://git.example.test")
    host = await routing.host_for(uuid.uuid4())
    assert isinstance(host, GitLabMergeRequests) and host.api.host_url == "https://git.example.test"
    _provider_of(monkeypatch, "gitlab", None)
    gitlab_default = await routing.host_for(uuid.uuid4())
    assert (
        isinstance(gitlab_default, GitLabMergeRequests)
        and gitlab_default.api.host_url == "https://gitlab.com"
    )


async def test_a_github_repository_without_the_app_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    routing = _routing(CodeHosts(_settings(), None))
    _provider_of(monkeypatch, "github", None)
    with pytest.raises(PublishRefused) as raised:
        await routing.host_for(uuid.uuid4())
    assert raised.value.reason == "provider_not_configured"


async def test_a_bad_host_url_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    routing = _routing(CodeHosts(_settings(), None))
    _provider_of(monkeypatch, "gitlab", "ftp://nope")
    with pytest.raises(PublishRefused) as raised:
        await routing.host_for(uuid.uuid4())
    assert raised.value.reason == "bad_host_url"


async def test_open_or_update_goes_to_the_chosen_host(monkeypatch: pytest.MonkeyPatch) -> None:
    routing = _routing(CodeHosts(_settings(), None))
    seen: list[str] = []

    class Chosen:
        async def open_or_update(self, spec: MergeRequestSpec) -> str:
            seen.append(spec.branch_name)
            return "ref"

    async def host_for(work_item_id: uuid.UUID) -> Chosen:
        return Chosen()

    monkeypatch.setattr(routing, "host_for", host_for)
    spec = MergeRequestSpec(
        work_item_id=str(uuid.uuid4()),
        repo_full_name="a/b",
        base_branch="main",
        branch_name="aegis/x",
        title="t",
        commit_message="m",
        body="b",
        diff="d",
    )
    assert await routing.open_or_update(spec) == "ref"  # type: ignore[comparison-overlap]
    assert seen == ["aegis/x"]


# ---- the poller reads GitLab through the same path ---------------------------------------------


class _Session:
    def __init__(self, rows: dict[type, object]) -> None:
        self._rows = rows

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get(self, model: type, key: object) -> object:
        return self._rows[model]

    def expunge(self, obj: object) -> None:
        return None


async def test_a_merged_gitlab_request_is_read_with_the_gitlab_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = SimpleNamespace(
        id=uuid.uuid4(),
        pr_number=4,
        repository_id=uuid.uuid4(),
        status="PR_OPEN",
        repo_full_name="group/sub/shop",
        head_sha="a" * 40,
    )
    repository = SimpleNamespace(provider="gitlab", host_url="https://git.example.test")
    from aegis_sdlc.models.tables import WorkItem

    session = _Session({WorkItem: item, Repository: repository})
    github = FakeGitHub()
    hosts = CodeHosts(_settings(), github)  # type: ignore[arg-type]
    gitlab = hosts.gitlab("https://git.example.test")
    asked: list[tuple[str, str, int]] = []

    async def get_pull(owner: str, repo: str, number: int) -> PullInfo:
        asked.append((owner, repo, number))
        return _pull()

    monkeypatch.setattr(gitlab, "get_pull", get_pull)
    signals: list[Any] = []

    async def record(factory: object, **kwargs: Any) -> None:
        signals.append(kwargs["signal"])

    monkeypatch.setattr(sync, "record_git_signal", record)
    result = await sync.sync_pull_request(
        lambda: session,  # type: ignore[arg-type]
        hosts,
        work_item_id=item.id,
        settings=_settings(),
        dispatcher=object(),  # type: ignore[arg-type]
    )
    assert result == "merged"
    assert asked == [("group/sub", "shop", 4)]
    assert "get" not in github.calls
    assert signals == [PrMerged(by="alice")]


async def test_an_item_of_an_unconfigured_provider_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    from aegis_sdlc.models.tables import WorkItem

    item = SimpleNamespace(
        id=uuid.uuid4(),
        pr_number=4,
        repository_id=uuid.uuid4(),
        status="PR_OPEN",
        repo_full_name="acme/shop",
        head_sha="a" * 40,
    )
    session = _Session({WorkItem: item, Repository: SimpleNamespace(provider="github", host_url=None)})
    result = await sync.sync_pull_request(
        lambda: session,  # type: ignore[arg-type]
        CodeHosts(_settings(), None),
        work_item_id=item.id,
        settings=_settings(),
        dispatcher=object(),  # type: ignore[arg-type]
    )
    assert result == "skipped"


# ---- the migration chain -----------------------------------------------------------------------


def test_the_migrations_have_one_head_and_providers_follow_the_v5_stages() -> None:
    config = Config(str(Path(migrate.__file__).parent.parent.parent.parent / "alembic.ini"))
    config.set_main_option("script_location", str(migrate.MIGRATIONS_DIR))
    script = ScriptDirectory.from_config(config)
    # 0010 (Bitbucket and Azure DevOps), 0011 (host webhooks), 0012 (the revert event) and 0013 (screenshots) follow;
    # the chain stays linear from base to head
    assert script.get_heads() == ["0017_approval_binding"]
    revision = script.get_revision("0009_git_providers")
    assert revision is not None and revision.down_revision == "0008_v5_stages_events"
    assert all(len(r.nextrev) <= 1 for r in script.walk_revisions())


def test_the_model_and_the_migration_agree_on_the_provider_values() -> None:
    from aegis_sdlc.core.domain import GitProvider

    # 0009 allowed github and gitlab; 0010 widens the constraint to the four values of the enum
    assert [p.value for p in GitProvider][:2] == ["github", "gitlab"]
    source = (Path(migrate.MIGRATIONS_DIR) / "versions" / "0009_git_providers.py").read_text()
    assert "provider IN ('github', 'gitlab')" in source


# ---- the CLI -----------------------------------------------------------------------------------


@pytest.fixture
def added(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def add_repository(session: object, **kwargs: Any) -> None:
        calls.append(kwargs)

    def in_session(work: Callable[[AsyncSession], Awaitable[Any]]) -> Any:
        import asyncio

        return asyncio.run(work(None))  # type: ignore[arg-type]

    monkeypatch.setattr(clients_repo, "add_repository", add_repository)
    monkeypatch.setattr(cli, "_in_session", in_session)
    # the operator's settings: one self-managed GitLab listed
    monkeypatch.setattr(cli, "get_settings", _settings)
    return calls


def test_repo_add_defaults_to_github(added: list[dict[str, Any]]) -> None:
    result = runner.invoke(cli.app, ["repo", "add", "aegis", "acme", "shop", "main"])
    assert result.exit_code == 0, result.output
    assert added[0]["provider"] == "github" and added[0]["host_url"] is None


def test_repo_add_gitlab_stores_the_provider_and_the_default_host(added: list[dict[str, Any]]) -> None:
    result = runner.invoke(cli.app, ["repo", "add", "aegis", "acme", "shop", "main", "--provider", "gitlab"])
    assert result.exit_code == 0, result.output
    assert added[0]["provider"] == "gitlab" and added[0]["host_url"] == "https://gitlab.com"


def test_repo_add_gitlab_with_a_self_managed_host_and_subgroups(added: list[dict[str, Any]]) -> None:
    args = ["repo", "add", "aegis", "team/web", "shop", "main", "--provider", "gitlab"]
    result = runner.invoke(cli.app, [*args, "--host-url", "https://Git.Example.test/"])
    assert result.exit_code == 0, result.output
    assert added[0]["owner"] == "team/web" and added[0]["host_url"] == "https://git.example.test"
    assert "on https://git.example.test" in result.output


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--provider", "gitlab", "--host-url", "ftp://x.test"], "--host-url"),
        (["--provider", "gitlab", "--host-url", "https://u:p@x.test"], "--host-url"),
        (["--host-url", "https://git.example.test"], "only for --provider gitlab"),
    ],
)
def test_repo_add_refuses_a_bad_host_url_before_the_database(
    added: list[dict[str, Any]], extra: list[str], message: str
) -> None:
    result = runner.invoke(cli.app, ["repo", "add", "aegis", "acme", "shop", "main", *extra])
    assert result.exit_code == 1 and message in result.output and added == []


def test_repo_add_refuses_an_unknown_provider_and_a_bad_gitlab_name(added: list[dict[str, Any]]) -> None:
    unknown = runner.invoke(cli.app, ["repo", "add", "aegis", "acme", "shop", "main", "--provider", "svn"])
    assert unknown.exit_code == 2
    bad = runner.invoke(cli.app, ["repo", "add", "aegis", "acme", "sho p", "main", "--provider", "gitlab"])
    assert bad.exit_code == 1 and added == []


def test_repo_set_source_accepts_a_gitlab_project_url() -> None:
    assert repo_registry.SOURCE_PATTERN.fullmatch("https://gitlab.com/group/sub/shop")
    assert repo_registry.SOURCE_PATTERN.fullmatch("https://git.example.test:8443/group/shop")
    assert repo_registry.SOURCE_PATTERN.fullmatch("https://github.com/acme/shop")
    assert not repo_registry.SOURCE_PATTERN.fullmatch("http://gitlab.com/group/shop")
    assert not repo_registry.SOURCE_PATTERN.fullmatch("https://gitlab.com/shop")
    assert not repo_registry.SOURCE_PATTERN.fullmatch("https://user:pw@gitlab.com/group/shop")
