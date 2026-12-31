"""Code hosts: the provider-neutral interface, the GitHub adapter, and the per-repository choice of host.

`repositories.provider` (`github`, `gitlab`, `bitbucket` or `azure`) and `repositories.host_url` say which code host a
repository lives on. Everything the service needs from a host is `CodeHost`; `GitLabApi`, `BitbucketApi` and
`AzureDevOpsApi` implement it directly and `GitHubCodeHost` wraps the existing `GitHubApi` without changing it. `CodeHosts`
builds the clients of one task (one per host) and hands out the right one for a repository. `RoutingMergeRequests` is the
`MergeRequestHost` of the publisher: it looks the repository of the work item up and uses `GitHubMergeRequests`,
`GitLabMergeRequests` or `RestMergeRequests` (Bitbucket, Azure DevOps).

The readers of the poller and of the deployment checker need only `GitReader` (state of a merge request, CI evidence);
`resolve_reader` accepts either a single reader (tests, GitHub-only setups) or `CodeHosts`.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Collection, Mapping
from typing import Any, Protocol, runtime_checkable

import httpx
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.azure_api import DEFAULT_HOST_URL as AZURE_HOST_URL
from aegis_sdlc.integrations.code_hosts.azure_api import AzureDevOpsApi, azure_configured, split_azure
from aegis_sdlc.integrations.code_hosts.bitbucket_api import (
    BitbucketApi,
    bitbucket_configured,
    normalize_bitbucket_host,
    split_bitbucket,
)
from aegis_sdlc.integrations.code_hosts.github import GITHUB_HOST_URL, GitHubMergeRequests, split_repo
from aegis_sdlc.integrations.code_hosts.github_api import (
    CiEvidence,
    GitHubApi,
    GitHubError,
    PullInfo,
    ReviewInfo,
    credentials_from_settings,
)
from aegis_sdlc.integrations.code_hosts.gitlab import GitLabMergeRequests, split_project
from aegis_sdlc.integrations.code_hosts.gitlab_api import (
    DEFAULT_HOST_URL,
    CloneCredentials,
    GitLabApi,
    allowed_host_url,
    gitlab_configured,
    normalize_host_url,
)
from aegis_sdlc.integrations.code_hosts.port import (
    MergeRequestHost,
    MergeRequestRef,
    MergeRequestSpec,
    PublishRefused,
)
from aegis_sdlc.integrations.code_hosts.rest_publisher import RestMergeRequests
from aegis_sdlc.models.tables import Repository, WorkItem
from aegis_sdlc.sandbox.client import SandboxClient

logger = logging.getLogger(__name__)

GITHUB = "github"
GITLAB = "gitlab"
BITBUCKET = "bitbucket"
AZURE = "azure"
PROVIDERS: tuple[str, ...] = (GITHUB, GITLAB, BITBUCKET, AZURE)


def split_full_name(provider: str, full_name: str) -> tuple[str, str]:
    """A work item's repository name as (owner, name) by the rules of its provider.

    GitHub `owner/name`; GitLab `group[/subgroup...]/project`; Bitbucket `workspace/repo`; Azure DevOps
    `organization/project/repo` (owner is `organization/project`).

    Raises:
        PublishRefused: `bad_repository` when the name does not have that shape.
    """
    if provider == GITLAB:
        return split_project(full_name)
    if provider == BITBUCKET:
        return split_bitbucket(full_name)
    if provider == AZURE:
        return split_azure(full_name)
    return split_repo(full_name)


def other_hosts_configured(settings: Settings) -> bool:
    """True when a GitLab, Bitbucket or Azure DevOps token is set (service-wide or for any repository)."""
    return gitlab_configured(settings) or bitbucket_configured(settings) or azure_configured(settings)


def host_url_for(provider: str, value: str | None, listed: Collection[str] = ()) -> str | None:
    """The `host_url` to store for a repository: None for GitHub, else the normalized URL or the host's default.

    `listed` holds the self-managed hosts an operator allowed (`Settings.code_hosts`).

    Raises:
        ValueError: The URL is not usable for this provider, or the host is not allowed.
    """
    if provider == GITLAB:
        return allowed_host_url(normalize_host_url(value), DEFAULT_HOST_URL, listed)
    if provider == BITBUCKET:
        return normalize_bitbucket_host(value)
    if provider == AZURE:
        return allowed_host_url(normalize_host_url(value, AZURE_HOST_URL), AZURE_HOST_URL, listed)
    if value is not None:
        raise ValueError("a host URL is only for gitlab, bitbucket and azure")
    return None


class GitReader(Protocol):
    """The two reads the poller and the deployment checker make (`GitHubApi` and `GitLabApi` both have them)."""

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo: ...

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence: ...


@runtime_checkable
class ReviewReader(Protocol):
    """A reader that can re-read one review from the host (GitHub only: the others never start a rework round)."""

    async def get_review(self, owner: str, repo: str, number: int, review_id: int) -> ReviewInfo: ...


class CodeHost(Protocol):
    """Everything the service needs from a code host. A merge request is a "pull", its `iid` or number the id.

    There is no merge method on purpose (invariant 4).
    """

    provider: str

    async def clone_credentials(self, owner: str, repo: str) -> CloneCredentials:
        """URL, git user and short-lived or access token for the sandbox's one clone or push exec."""
        ...

    async def branch_is_protected(self, owner: str, repo: str, branch: str) -> bool: ...

    async def find_pull(self, owner: str, repo: str, branch: str) -> PullInfo | None: ...

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo:
        """State (`open`/`closed`, `merged`), head commit, merge commit and who merged."""
        ...

    async def create_pull(
        self,
        owner: str,
        repo: str,
        *,
        title: str,
        body: str,
        head: str,
        base: str,
        draft: bool,
        labels: tuple[str, ...] = (),
    ) -> PullInfo: ...

    async def update_pull(self, owner: str, repo: str, number: int, *, title: str, body: str) -> PullInfo: ...

    async def add_labels(self, owner: str, repo: str, number: int, labels: tuple[str, ...]) -> None: ...

    async def comment(self, owner: str, repo: str, number: int, text: str) -> None: ...

    async def revert_pull(
        self, owner: str, repo: str, number: int, *, title: str, body: str, draft: bool
    ) -> PullInfo:
        """Open a pull request that reverts the merged pull request `number`; it is never merged here.

        Raises:
            PublishRefused: `revert_not_supported` when the host or the change cannot be reverted this way.
        """
        ...

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence:
        """What CI said for a commit, for `git.ci.summarize` (green, red, running or none)."""
        ...

    async def aclose(self) -> None: ...


class GitHubCodeHost:
    """`CodeHost` over the existing `GitHubApi`: thin delegation, nothing about GitHub behaviour changes.

    Args:
        api: The GitHub client of this task.
    """

    provider = GITHUB

    def __init__(self, api: GitHubApi) -> None:
        self._api = api

    @property
    def api(self) -> GitHubApi:
        """The wrapped client."""
        return self._api

    async def clone_credentials(self, owner: str, repo: str) -> CloneCredentials:
        """A one-repository installation token and the github.com URL (user `x-access-token`)."""
        token = await self._api.installation_token(owner, repo)
        return CloneCredentials(
            url=f"{GITHUB_HOST_URL}/{owner}/{repo}", username="x-access-token", token=token
        )

    async def branch_is_protected(self, owner: str, repo: str, branch: str) -> bool:
        return await self._api.branch_is_protected(owner, repo, branch)

    async def branch_head(self, owner: str, repo: str, branch: str) -> str | None:
        return await self._api.branch_head(owner, repo, branch)

    async def find_pull(self, owner: str, repo: str, branch: str) -> PullInfo | None:
        return await self._api.find_pull(owner, repo, branch)

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo:
        return await self._api.get_pull(owner, repo, number)

    async def get_review(self, owner: str, repo: str, number: int, review_id: int) -> ReviewInfo:
        return await self._api.get_review(owner, repo, number, review_id)

    async def create_pull(
        self,
        owner: str,
        repo: str,
        *,
        title: str,
        body: str,
        head: str,
        base: str,
        draft: bool,
        labels: tuple[str, ...] = (),
    ) -> PullInfo:
        """Open the pull request, then label it (a label that cannot be set does not fail the publish)."""
        pull = await self._api.create_pull(
            owner, repo, title=title, body=body, head=head, base=base, draft=draft
        )
        try:
            await self._api.add_labels(owner, repo, pull.number, labels)
        except GitHubError as exc:
            logger.warning("could not label the pull request", extra={"context": {"status": exc.status}})
        return pull

    async def update_pull(self, owner: str, repo: str, number: int, *, title: str, body: str) -> PullInfo:
        return await self._api.update_pull(owner, repo, number, title=title, body=body)

    async def add_labels(self, owner: str, repo: str, number: int, labels: tuple[str, ...]) -> None:
        await self._api.add_labels(owner, repo, number, labels)

    async def comment(self, owner: str, repo: str, number: int, text: str) -> None:
        await self._api.comment(owner, repo, number, text)

    async def revert_pull(
        self, owner: str, repo: str, number: int, *, title: str, body: str, draft: bool
    ) -> PullInfo:
        return await self._api.revert_pull(owner, repo, number, title=title, body=body, draft=draft)

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence:
        return await self._api.ci_evidence(owner, repo, sha)

    async def aclose(self) -> None:
        await self._api.aclose()


class CodeHosts:
    """The clients of one task: the GitHub client (when the App is configured) and one GitLab client per host.

    Args:
        settings: Service settings.
        github: The GitHub client, or None when the GitHub App is not configured.
        transport: An httpx transport for the GitLab clients; tests pass a mock.
        environ: Where per-repository GitLab tokens are read from; tests pass a dict.
        sleep: Awaitable sleep for the GitLab clients; tests pass a recorder.
    """

    def __init__(
        self,
        settings: Settings,
        github: GitHubApi | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        environ: Mapping[str, str] | None = None,
        sleep: Callable[[float], Any] | None = None,
    ) -> None:
        self._settings = settings
        self._github = github
        self._transport = transport
        self._environ = environ
        self._sleep = sleep
        self._gitlab: dict[str, GitLabApi] = {}
        self._bitbucket: BitbucketApi | None = None
        self._azure: dict[str, AzureDevOpsApi] = {}

    @classmethod
    def from_settings(cls, settings: Settings) -> CodeHosts:
        """The clients the settings allow: GitHub only when the App is configured; GitLab is built on demand."""
        github = (
            GitHubApi(settings, credentials_from_settings(settings)) if settings.github_configured else None
        )
        return cls(settings, github)

    @property
    def github(self) -> GitHubApi | None:
        """The GitHub client, if the App is configured."""
        return self._github

    def gitlab(self, host_url: str | None = None) -> GitLabApi:
        """The GitLab client of a host (`https://gitlab.com` when None), created once.

        Raises:
            ValueError: `host_url` is not a plain http(s) host URL.
        """
        key = normalize_host_url(host_url)
        if key not in self._gitlab:
            self._gitlab[key] = GitLabApi(self._settings, key, self._transport, **self._extra())
        return self._gitlab[key]

    def _extra(self) -> dict[str, Any]:
        extra: dict[str, Any] = {}
        if self._environ is not None:
            extra["environ"] = self._environ
        if self._sleep is not None:
            extra["sleep"] = self._sleep
        return extra

    def bitbucket(self) -> BitbucketApi:
        """The Bitbucket Cloud client, created once."""
        if self._bitbucket is None:
            self._bitbucket = BitbucketApi(self._settings, self._transport, **self._extra())
        return self._bitbucket

    def azure(self, host_url: str | None = None) -> AzureDevOpsApi:
        """The Azure DevOps client of a host (`https://dev.azure.com` when None), created once.

        Raises:
            ValueError: `host_url` is not a plain http(s) host URL.
        """
        key = normalize_host_url(host_url, AZURE_HOST_URL)
        if key not in self._azure:
            self._azure[key] = AzureDevOpsApi(self._settings, key, self._transport, **self._extra())
        return self._azure[key]

    def reader(self, provider: str, host_url: str | None = None) -> GitReader | None:
        """The reader for a repository's provider; None when that provider is not usable (no GitHub App)."""
        return self.code_host(provider, host_url)

    def code_host(self, provider: str, host_url: str | None = None) -> CodeHost | None:
        """The `CodeHost` for a provider, or None for GitHub without the App and for an unknown provider."""
        if provider == GITHUB:
            return GitHubCodeHost(self._github) if self._github is not None else None
        try:
            if provider == GITLAB:
                return self.gitlab(host_url)
            if provider == BITBUCKET:
                normalize_bitbucket_host(host_url)
                return self.bitbucket()
            if provider == AZURE:
                return self.azure(host_url)
        except ValueError:
            return None
        return None

    async def aclose(self) -> None:
        """Release every HTTP client."""
        if self._github is not None:
            await self._github.aclose()
        for api in self._gitlab.values():
            await api.aclose()
        if self._bitbucket is not None:
            await self._bitbucket.aclose()
        for azure in self._azure.values():
            await azure.aclose()


def resolve_reader(source: GitReader | CodeHosts, provider: str, host_url: str | None) -> GitReader | None:
    """The reader for a repository: `source` itself when it is one client, else the one `CodeHosts` picks."""
    if isinstance(source, CodeHosts):
        return source.reader(provider, host_url)
    return source


async def repository_of_work_item(
    factory: async_sessionmaker[AsyncSession], work_item_id: uuid.UUID
) -> tuple[str, str | None]:
    """(provider, host_url) of the repository a work item belongs to; GitHub when there is none to find."""
    async with factory() as session:
        row = await session.execute(
            sa.select(Repository.provider, Repository.host_url)
            .join(WorkItem, WorkItem.repository_id == Repository.id)
            .where(WorkItem.id == work_item_id)
        )
        found = row.first()
    return (found[0], found[1]) if found is not None else (GITHUB, None)


class RoutingMergeRequests:
    """The publisher's `MergeRequestHost`: GitHub, GitLab, Bitbucket or Azure DevOps, by the provider of the work item's repository.

    Args:
        settings: Service settings.
        hosts: The clients of this task.
        sandbox: The sandbox plane that pushes the branch.
        factory: Session factory.
    """

    def __init__(
        self,
        settings: Settings,
        hosts: CodeHosts,
        sandbox: SandboxClient,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self._settings = settings
        self._hosts = hosts
        self._sandbox = sandbox
        self._factory = factory

    async def host_for(self, work_item_id: uuid.UUID) -> MergeRequestHost:
        """The merge-request host of this work item's repository.

        Raises:
            PublishRefused: `provider_not_configured` (GitHub without the App) or `bad_host_url`.
        """
        provider, host_url = await repository_of_work_item(self._factory, work_item_id)
        if provider == GITLAB:
            try:
                api = self._hosts.gitlab(host_url or DEFAULT_HOST_URL)
            except ValueError:
                raise PublishRefused(
                    "bad_host_url", "the repository's host URL is not a valid GitLab host"
                ) from None
            return GitLabMergeRequests(self._settings, api, self._sandbox, self._factory)
        if provider in (BITBUCKET, AZURE):
            return self._rest_host(provider, host_url)
        github = self._hosts.github
        if github is None:
            raise PublishRefused("provider_not_configured", "the GitHub App is not configured")
        return GitHubMergeRequests(self._settings, github, self._sandbox, self._factory)

    def _rest_host(self, provider: str, host_url: str | None) -> RestMergeRequests:
        settings = self._settings
        try:
            if provider == BITBUCKET:
                normalize_bitbucket_host(host_url)
                return RestMergeRequests(
                    settings,
                    self._hosts.bitbucket(),
                    self._sandbox,
                    self._factory,
                    split=split_bitbucket,
                    require_protected_base=settings.bitbucket_require_protected_base,
                    draft=settings.bitbucket_draft_pr,
                )
            return RestMergeRequests(
                settings,
                self._hosts.azure(host_url or AZURE_HOST_URL),
                self._sandbox,
                self._factory,
                split=split_azure,
                require_protected_base=settings.azure_devops_require_branch_policy,
                draft=settings.azure_devops_draft_pr,
            )
        except ValueError:
            raise PublishRefused(
                "bad_host_url", f"the repository's host URL is not a valid {provider} host"
            ) from None

    async def open_or_update(self, spec: MergeRequestSpec) -> MergeRequestRef:
        """Publish through the host of the repository of `spec.work_item_id`."""
        host = await self.host_for(uuid.UUID(spec.work_item_id))
        return await host.open_or_update(spec)
