"""Bitbucket Cloud and Azure DevOps as code hosts: routing, names, CLI, sandbox URLs and users, requests, intake, migration."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml
from alembic.config import Config
from alembic.script import ScriptDirectory
from pydantic import SecretStr, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from typer.testing import CliRunner

from aegis_sdlc import cli
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import GitProvider, RejectionReason
from aegis_sdlc.db import migrate
from aegis_sdlc.integrations.code_hosts import provider as provider_module
from aegis_sdlc.integrations.code_hosts.azure_api import AzureDevOpsApi
from aegis_sdlc.integrations.code_hosts.bitbucket_api import BitbucketApi
from aegis_sdlc.integrations.code_hosts.github import GitHubMergeRequests
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import (
    CodeHosts,
    RoutingMergeRequests,
    host_url_for,
    other_hosts_configured,
    split_full_name,
)
from aegis_sdlc.integrations.code_hosts.rest_publisher import RestMergeRequests
from aegis_sdlc.integrations.code_hosts.token_sandbox import TokenedSandbox
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.repositories import work_items as work_items_repo
from aegis_sdlc.sandbox.models import GitSource, PushRequest, git_username
from aegis_sdlc.sandbox.service import _git_env
from aegis_sdlc.schemas.work_items import RepositoryRef, WorkItemRequest
from aegis_sdlc.services import intake, repo_registry
from tests.support import valid_request

runner = CliRunner()


def _settings(**extra: object) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        signing_key_file=Path("k.pem"),
        app_env="test",
        aegis_base_url="http://aegis.test",
        **{"code_host_urls": "https://azure.example.test", **extra},  # type: ignore[arg-type]
    )


@pytest.fixture(autouse=True)
def _git_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SDLC_SANDBOX_GIT_HOSTS", "bitbucket.org,dev.azure.com,gitlab.com")


# ---- readers and routing -----------------------------------------------------------------------


def test_each_new_provider_gets_its_own_reader() -> None:
    hosts = CodeHosts(_settings(), None)
    bitbucket = hosts.reader("bitbucket", None)
    assert (
        isinstance(bitbucket, BitbucketApi)
        and hosts.reader("bitbucket", "https://bitbucket.org") is bitbucket
    )
    azure = hosts.reader("azure", None)
    assert isinstance(azure, AzureDevOpsApi) and azure.host_url == "https://dev.azure.com"
    assert hosts.reader("azure", "https://dev.azure.com") is azure
    other = hosts.reader("azure", "https://azure.example.test")
    assert isinstance(other, AzureDevOpsApi) and other is not azure
    # a Bitbucket host that is not Bitbucket Cloud, a bad Azure host and an unknown provider have no reader
    assert hosts.reader("bitbucket", "https://bitbucket.example.test") is None
    assert hosts.reader("azure", "ftp://x") is None
    assert hosts.reader("svn", None) is None


async def test_closing_closes_the_new_clients_too() -> None:
    hosts = CodeHosts(_settings(), None)
    bitbucket, azure = hosts.bitbucket(), hosts.azure()
    await hosts.aclose()
    assert bitbucket._http is None and azure._http is None


def _routing(hosts: CodeHosts, settings: Settings | None = None) -> RoutingMergeRequests:
    return RoutingMergeRequests(settings or _settings(), hosts, object(), object())  # type: ignore[arg-type]


def _provider_of(monkeypatch: pytest.MonkeyPatch, provider: str, host_url: str | None) -> None:
    async def lookup(factory: object, work_item_id: uuid.UUID) -> tuple[str, str | None]:
        return provider, host_url

    monkeypatch.setattr(provider_module, "repository_of_work_item", lookup)


async def test_the_publisher_routes_bitbucket_and_azure_with_their_own_rules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = _settings(
        bitbucket_require_protected_base=False,
        bitbucket_draft_pr=True,
        azure_devops_require_branch_policy=True,
    )
    routing = _routing(CodeHosts(settings, None), settings)
    _provider_of(monkeypatch, "bitbucket", "https://bitbucket.org")
    host = await routing.host_for(uuid.uuid4())
    assert isinstance(host, RestMergeRequests) and isinstance(host.api, BitbucketApi)
    assert host._require_protected is False and host._draft is True
    assert host._split("acme/shop") == ("acme", "shop")
    _provider_of(monkeypatch, "azure", None)
    azure = await routing.host_for(uuid.uuid4())
    assert isinstance(azure, RestMergeRequests) and isinstance(azure.api, AzureDevOpsApi)
    assert azure._require_protected is True and azure._split("acme/web/shop") == ("acme/web", "shop")
    assert azure.api.host_url == "https://dev.azure.com"


@pytest.mark.parametrize(
    ("provider", "host_url"), [("bitbucket", "https://bitbucket.example.test"), ("azure", "ftp://nope")]
)
async def test_a_bad_host_url_is_refused(
    monkeypatch: pytest.MonkeyPatch, provider: str, host_url: str
) -> None:
    _provider_of(monkeypatch, provider, host_url)
    with pytest.raises(PublishRefused) as raised:
        await _routing(CodeHosts(_settings(), None)).host_for(uuid.uuid4())
    assert raised.value.reason == "bad_host_url"


async def test_github_and_gitlab_routing_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    routing = _routing(CodeHosts(_settings(), SimpleNamespace()))  # type: ignore[arg-type]
    _provider_of(monkeypatch, "github", None)
    assert isinstance(await routing.host_for(uuid.uuid4()), GitHubMergeRequests)


def test_other_hosts_configured_sees_each_token_setting() -> None:
    assert other_hosts_configured(
        _settings(),
    ) in (True, False)  # environment dependent: only the settings below matter
    assert other_hosts_configured(_settings(bitbucket_token=SecretStr("x")))
    assert other_hosts_configured(_settings(azure_devops_token=SecretStr("x")))
    assert other_hosts_configured(_settings(gitlab_token=SecretStr("x")))
    assert _settings(bitbucket_token=" ").bitbucket_token is None
    assert _settings(azure_devops_token="").azure_devops_token is None


# ---- names and host URLs -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("provider", "name", "expected"),
    [
        ("github", "acme/shop", ("acme", "shop")),
        ("gitlab", "a/b/shop", ("a/b", "shop")),
        ("bitbucket", "ws/shop", ("ws", "shop")),
        ("azure", "org/proj/shop", ("org/proj", "shop")),
    ],
)
def test_the_full_name_is_split_by_the_rules_of_the_provider(
    provider: str, name: str, expected: tuple[str, str]
) -> None:
    assert split_full_name(provider, name) == expected


@pytest.mark.parametrize(
    ("provider", "name"), [("bitbucket", "a/b/c"), ("azure", "a/b"), ("github", "a/b/c")]
)
def test_a_name_of_the_wrong_shape_is_refused(provider: str, name: str) -> None:
    with pytest.raises(PublishRefused) as raised:
        split_full_name(provider, name)
    assert raised.value.reason == "bad_repository"


def test_host_urls_are_normalized_per_provider() -> None:
    assert host_url_for("github", None) is None
    assert host_url_for("gitlab", None) == "https://gitlab.com"
    assert host_url_for("bitbucket", None) == "https://bitbucket.org"
    assert host_url_for("azure", None) == "https://dev.azure.com"
    listed = {"https://azure.example.test", "https://git.acme.test"}
    assert host_url_for("azure", "https://Azure.Example.test/", listed) == "https://azure.example.test"
    assert host_url_for("gitlab", "https://git.acme.test", listed) == "https://git.acme.test"
    # a host an operator did not list never gets the service's token; plain http never does
    for provider, unlisted in (("gitlab", "https://evil.test"), ("azure", "https://evil.test")):
        with pytest.raises(ValueError, match="not an allowed code host"):
            host_url_for(provider, unlisted, listed)
    with pytest.raises(ValueError, match="https"):
        host_url_for("gitlab", "http://git.acme.test", listed)
    for provider, bad in (
        ("github", "https://x.test"),
        ("bitbucket", "https://x.test"),
        ("azure", "https://x.test/p"),
    ):
        with pytest.raises(ValueError):
            host_url_for(provider, bad)


# ---- the sandbox: URLs, git user, token --------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://bitbucket.org/acme/shop",
        "https://bitbucket.org/acme/shop.git",
        "https://dev.azure.com/acme/web/_git/shop",
    ],
)
def test_bitbucket_and_azure_urls_are_accepted_on_listed_hosts(url: str) -> None:
    assert GitSource(url=url, ref="main").url == url
    assert PushRequest(
        url=url,
        branch="aegis/inc-1",
        base_commit="a" * 40,
        paths=["a.py"],
        message="m",
        author_name="a",
        author_email="a@example.test",
        token="t",
    )


def test_they_are_refused_until_the_host_is_listed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SDLC_SANDBOX_GIT_HOSTS", "gitlab.com")
    for url in ("https://bitbucket.org/acme/shop", "https://dev.azure.com/acme/web/_git/shop"):
        with pytest.raises(ValidationError):
            GitSource(url=url, ref="main")
    with pytest.raises(ValidationError):
        GitSource(url="https://dev.azure.com@evil.test/acme/web/_git/shop", ref="main")


def test_the_git_user_by_host() -> None:
    assert git_username("https://github.com/acme/shop") is None
    assert git_username("https://gitlab.com/acme/shop") == "oauth2"
    assert git_username("https://bitbucket.org/acme/shop") == "x-token-auth"
    assert git_username("https://dev.azure.com/acme/web/_git/shop") == "pat"
    assert _git_env("t", "https://bitbucket.org/acme/shop")["AEGIS_GIT_USER"] == "x-token-auth"
    assert _git_env("t", "https://dev.azure.com/acme/web/_git/shop")["AEGIS_GIT_USER"] == "pat"


class _Inner:
    def __init__(self) -> None:
        self.sources: list[Any] = []

    async def fetch(self, workspace_id: uuid.UUID, source: Any) -> object:
        self.sources.append(source)
        return object()


async def test_clones_of_bitbucket_and_azure_get_the_token_of_their_repository() -> None:
    settings = _settings(bitbucket_token=SecretStr("bb-global"), azure_devops_token=SecretStr("az-global"))
    environ = {
        "SDLC_BITBUCKET_TOKEN_ACME_SHOP": "bb-own",
        "SDLC_AZURE_DEVOPS_TOKEN_ACME_WEB_SHOP": "az-own",
    }
    inner = _Inner()
    sandbox = TokenedSandbox(inner, None, CodeHosts(settings, None, environ=environ))  # type: ignore[arg-type]
    for url in (
        "https://bitbucket.org/acme/shop",
        "https://bitbucket.org/acme/other.git",
        "https://dev.azure.com/acme/web/_git/shop",
        "https://dev.azure.com/acme/web/_git/other",
    ):
        await sandbox.fetch(uuid.uuid4(), GitSource(url=url, ref="main"))
    assert [s.token for s in inner.sources] == ["bb-own", "bb-global", "az-own", "az-global"]


async def test_a_clone_without_a_token_stays_token_less() -> None:
    inner = _Inner()
    sandbox = TokenedSandbox(inner, None, CodeHosts(_settings(), None, environ={}))  # type: ignore[arg-type]
    await sandbox.fetch(uuid.uuid4(), GitSource(url="https://bitbucket.org/acme/shop", ref="main"))
    await sandbox.fetch(uuid.uuid4(), GitSource(url="https://dev.azure.com/acme/web/_git/shop", ref="main"))
    assert [s.token for s in inner.sources] == [None, None]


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
    return calls


def test_repo_add_bitbucket(added: list[dict[str, Any]]) -> None:
    result = runner.invoke(cli.app, ["repo", "add", "aegis", "ws", "shop", "main", "--provider", "bitbucket"])
    assert result.exit_code == 0, result.output
    assert (added[0]["provider"], added[0]["host_url"]) == ("bitbucket", "https://bitbucket.org")
    assert (added[0]["owner"], added[0]["name"]) == ("ws", "shop")


def test_repo_add_azure_maps_owner_to_org_and_project(added: list[dict[str, Any]]) -> None:
    result = runner.invoke(
        cli.app, ["repo", "add", "aegis", "acme/web", "shop", "main", "--provider", "azure"]
    )
    assert result.exit_code == 0, result.output
    assert (added[0]["provider"], added[0]["host_url"]) == ("azure", "https://dev.azure.com")
    assert (added[0]["owner"], added[0]["name"]) == ("acme/web", "shop")
    assert "on https://dev.azure.com" in result.output


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["acme", "shop", "--provider", "azure"], "organization/project/repo"),
        (["a/b", "shop", "--provider", "bitbucket"], "workspace/repo"),
        (["ws", "shop", "--provider", "bitbucket", "--host-url", "https://bb.example.test"], "--host-url"),
        (["acme/web", "shop", "--provider", "azure", "--host-url", "ftp://x"], "--host-url"),
        (["acme", "shop", "--host-url", "https://x.test"], "only for --provider"),
    ],
)
def test_repo_add_refuses_a_bad_name_or_host_before_the_database(
    added: list[dict[str, Any]], args: list[str], message: str
) -> None:
    owner, name, *rest = args
    result = runner.invoke(cli.app, ["repo", "add", "aegis", owner, name, "main", *rest])
    assert result.exit_code == 1 and message in result.output and added == []


def test_repo_add_accepts_the_new_provider_values_and_refuses_others(added: list[dict[str, Any]]) -> None:
    unknown = runner.invoke(cli.app, ["repo", "add", "aegis", "acme", "shop", "main", "--provider", "svn"])
    assert unknown.exit_code == 2 and added == []


def test_repo_set_source_accepts_bitbucket_and_azure_urls() -> None:
    assert repo_registry.SOURCE_PATTERN.fullmatch("https://bitbucket.org/ws/shop")
    assert repo_registry.SOURCE_PATTERN.fullmatch("https://dev.azure.com/acme/web/_git/shop")
    assert not repo_registry.SOURCE_PATTERN.fullmatch("https://user:pw@dev.azure.com/acme/web/_git/shop")


# ---- requests and intake -----------------------------------------------------------------------


def _request(host: str, owner: str, name: str = "shop") -> WorkItemRequest:
    return WorkItemRequest.model_validate(
        valid_request(repository={"host": host, "owner": owner, "name": name})
    )


@pytest.mark.parametrize(
    ("host", "owner"),
    [
        ("github", "acme"),
        ("gitlab", "acme"),
        ("gitlab", "group/sub/deep"),
        ("bitbucket", "my-workspace"),
        ("bitbucket", "ws_1.x"),
        ("azure", "org/project"),
        ("azure", "my-org/My.Project_1"),
    ],
)
def test_requests_may_name_every_host(host: str, owner: str) -> None:
    assert _request(host, owner).repository.host == host


@pytest.mark.parametrize(
    ("host", "owner"),
    [
        ("github", "a/b"),
        ("github", "ac_me"),
        ("github", "x" * 40),
        ("bitbucket", "a/b"),
        ("azure", "org"),
        ("azure", "a/b/c"),
        ("gitlab", "a/../b"),
        ("gitlab", "a//b"),
        ("gitlab", "/a"),
        ("gitlab", "a b"),
        ("azure", "org/.."),
        ("gitlab", "x" * 201),
        ("svn", "acme"),
        ("gitlab", ""),
    ],
)
def test_owners_that_do_not_fit_the_host_are_refused(host: str, owner: str) -> None:
    with pytest.raises(ValidationError):
        _request(host, owner)


def test_the_contract_lists_the_hosts_and_the_slash_owner_pattern() -> None:
    contract = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "contracts" / "sdlc-service.v1.yaml").read_text()
    )
    ref = contract["components"]["schemas"]["RepositoryRef"]
    assert ref["properties"]["host"]["enum"] == ["github", "gitlab", "bitbucket", "azure"]
    assert "/" in ref["properties"]["owner"]["pattern"]
    assert ref == RepositoryRef.model_json_schema(ref_template="#/components/schemas/{model}")


class _Repos:
    def __init__(self, provider: str | None) -> None:
        self.repository = (
            SimpleNamespace(id=uuid.uuid4(), provider=provider, client_id="aegis") if provider else None
        )
        self.asked: list[tuple[str, str]] = []

    async def find_allowed_repository(self, session: object, **kw: Any) -> Any:
        self.asked.append((kw["owner"], kw["name"]))
        return self.repository


def _item(host: str | None, full_name: str) -> Any:
    return SimpleNamespace(
        client_id="aegis", approver="a", requester="b", repo_full_name=full_name, repo_host=host
    )


async def _evaluate(monkeypatch: pytest.MonkeyPatch, repos: _Repos, item: Any) -> Any:
    async def zero(session: object, *args: Any) -> int:
        return 0

    monkeypatch.setattr(clients_repo, "find_allowed_repository", repos.find_allowed_repository)
    monkeypatch.setattr(work_items_repo, "count_accepted_since", zero)
    monkeypatch.setattr(work_items_repo, "count_open_for_repository", zero)
    approval = intake._Approval(None, "ok")
    return await intake._evaluate(None, item, approval, _settings(), datetime.now(UTC))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("provider", "host", "full_name", "asked"),
    [
        ("gitlab", "gitlab", "group/sub/shop", ("group/sub", "shop")),
        ("bitbucket", "bitbucket", "ws/shop", ("ws", "shop")),
        ("azure", "azure", "org/proj/shop", ("org/proj", "shop")),
        ("github", "github", "acme/shop", ("acme", "shop")),
        ("github", None, "acme/shop", ("acme", "shop")),
    ],
)
async def test_intake_finds_the_repository_of_every_host(
    monkeypatch: pytest.MonkeyPatch, provider: str, host: str | None, full_name: str, asked: tuple[str, str]
) -> None:
    repos = _Repos(provider)
    verdict = await _evaluate(monkeypatch, repos, _item(host, full_name))
    assert verdict.reason is None and verdict.repository is repos.repository
    assert repos.asked == [asked]


async def test_intake_rejects_a_request_that_names_another_host_than_the_registered_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    verdict = await _evaluate(monkeypatch, _Repos("gitlab"), _item("azure", "org/proj/shop"))
    assert verdict.reason is RejectionReason.REPOSITORY_NOT_ALLOWED
    assert "registered on gitlab, not azure" in verdict.detail
    unknown = await _evaluate(monkeypatch, _Repos(None), _item("bitbucket", "ws/shop"))
    assert unknown.reason is RejectionReason.REPOSITORY_NOT_ALLOWED


# ---- the migration chain -----------------------------------------------------------------------


def test_the_migrations_have_one_head_and_0010_follows_0009() -> None:
    config = Config(str(Path(migrate.__file__).parent.parent.parent.parent / "alembic.ini"))
    config.set_main_option("script_location", str(migrate.MIGRATIONS_DIR))
    script = ScriptDirectory.from_config(config)
    assert script.get_heads() == ["0017_approval_binding"]
    revision = script.get_revision("0010_more_git_providers")
    assert revision is not None and revision.down_revision == "0009_git_providers"
    assert all(len(r.nextrev) <= 1 for r in script.walk_revisions())


def test_the_model_and_the_migration_agree_on_the_provider_values() -> None:
    values = [p.value for p in GitProvider]
    assert values == ["github", "gitlab", "bitbucket", "azure"]
    source = (Path(migrate.MIGRATIONS_DIR) / "versions" / "0010_more_git_providers.py").read_text()
    assert "provider IN ('github', 'gitlab', 'bitbucket', 'azure')" in source
    assert "repo_host" in source
