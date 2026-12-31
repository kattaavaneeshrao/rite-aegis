"""The `MergeRequestHost` for Bitbucket Cloud and Azure DevOps: push the branch, open or update the pull request.

The same flow and the same refusals as `git.gitlab.GitLabMergeRequests`, for any client that has the `CodeHost` calls.
The push happens in sandboxd, from the workspace, with the token in the environment of that one git command
(`GIT_ASKPASS`); this class only fetches the credentials and hands them over. The token is never put in a log line, an
exception message or an event, and never reaches the agents. Nothing here merges: the port has no merge method, and the
target branch must be protected (checked at every publish) unless the operator switched the check off.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.github import _footer, _Pushed, check_branch
from aegis_sdlc.integrations.code_hosts.github_api import GitHubError, PullInfo
from aegis_sdlc.integrations.code_hosts.gitlab_api import CloneCredentials
from aegis_sdlc.integrations.code_hosts.port import MergeRequestRef, MergeRequestSpec, PublishRefused
from aegis_sdlc.integrations.code_hosts.rest_host import with_labels
from aegis_sdlc.repositories import workspaces as workspaces_repo
from aegis_sdlc.sandbox.client import SandboxClient, SandboxError
from aegis_sdlc.sandbox.models import PushRequest

logger = logging.getLogger(__name__)


class PullRequestApi(Protocol):
    """The calls the publisher makes (`BitbucketApi` and `AzureDevOpsApi` have them)."""

    provider: str
    supports_labels: bool

    async def clone_credentials(self, owner: str, repo: str) -> CloneCredentials: ...

    async def branch_is_protected(self, owner: str, repo: str, branch: str) -> bool: ...

    async def find_pull(self, owner: str, repo: str, branch: str) -> PullInfo | None: ...

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo: ...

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

    async def comment(self, owner: str, repo: str, number: int, text: str) -> None: ...

    async def aclose(self) -> None: ...


class RestMergeRequests:
    """Publishes to a Bitbucket Cloud or Azure DevOps repository with the repository's token.

    Args:
        settings: Service settings (author).
        api: The client of this task and host.
        sandbox: The sandbox plane that pushes the branch.
        factory: Session factory (the base commit of the workspace is kept in the database).
        split: Splits the work item's full name into (owner, name); raises `PublishRefused` when it is malformed.
        require_protected_base: Refuse when the target branch is not protected.
        draft: Open pull requests as drafts.
    """

    def __init__(
        self,
        settings: Settings,
        api: PullRequestApi,
        sandbox: SandboxClient,
        factory: async_sessionmaker[AsyncSession],
        *,
        split: Callable[[str], tuple[str, str]],
        require_protected_base: bool,
        draft: bool,
    ) -> None:
        self._settings = settings
        self._api = api
        self._sandbox = sandbox
        self._factory = factory
        self._split = split
        self._require_protected = require_protected_base
        self._draft = draft

    @property
    def api(self) -> PullRequestApi:
        """The client (the poller reads pull requests and CI through it)."""
        return self._api

    async def aclose(self) -> None:
        """Release the HTTP client."""
        await self._api.aclose()

    def _body(self, spec: MergeRequestSpec) -> str:
        body = spec.body + _footer(spec)
        # a host without labels gets them as a last line of the description, on every update too
        return body if self._api.supports_labels else with_labels(body, spec.labels)

    async def open_or_update(self, spec: MergeRequestSpec) -> MergeRequestRef:
        """Push the branch and open the pull request, or push a later round onto the open one.

        Raises:
            PublishRefused: The branch or repository is not allowed, the token is missing or refused, the target branch
                is not protected, the remote branch is not the one this item published, or the pull request was closed.
            GitHubError: The host failed or is rate limiting (the task retries the stage once).
        """
        owner, name = self._split(spec.repo_full_name)
        check_branch(spec.branch_name, spec.base_branch)
        if self._require_protected and not await self._api.branch_is_protected(owner, name, spec.base_branch):
            raise PublishRefused(
                "base_not_protected",
                f"{spec.base_branch} is not a protected branch, so the token could push or merge into it; "
                "protect it first",
            )
        credentials = await self._api.clone_credentials(owner, name)
        pushed = await self._push(spec, credentials.url, credentials.token)
        existing = await self._api.find_pull(owner, name, spec.branch_name)
        if existing is not None and existing.state != "open":
            raise PublishRefused("pull_request_closed", "the pull request of this branch is already closed")
        if existing is None:
            pull = await self._api.create_pull(
                owner,
                name,
                title=spec.title,
                body=spec.body + _footer(spec),
                head=spec.branch_name,
                base=spec.base_branch,
                draft=self._draft,
                labels=spec.labels,
            )
        else:
            pull = await self._api.update_pull(
                owner, name, existing.number, title=spec.title, body=self._body(spec)
            )
            if pushed.changed:
                await self._note_round(owner, name, pull.number, spec, pushed.head_sha)
        await self._require_head(owner, name, pull, pushed.head_sha)
        return MergeRequestRef(
            branch=spec.branch_name, number=pull.number, url=pull.url, head_sha=pushed.head_sha
        )

    async def _push(self, spec: MergeRequestSpec, url: str, token: str) -> _Pushed:
        if not spec.paths:
            raise PublishRefused("empty_change", "no changed files to push")
        base_commit = await self._base_commit(spec.work_item_id)
        try:
            result = await self._sandbox.push(
                uuid.UUID(spec.work_item_id),
                PushRequest(
                    url=url,
                    branch=spec.branch_name,
                    base_commit=base_commit,
                    expected_remote_head=spec.previous_head_sha,
                    paths=list(spec.paths),
                    message=spec.commit_message,
                    author_name=self._settings.github_commit_author_name,
                    author_email=self._settings.github_commit_author_email,
                    token=token,
                ),
            )
        except SandboxError as exc:
            if exc.code in ("branch_exists", "branch_moved", "empty_change"):
                raise PublishRefused(exc.code, exc.message) from None
            raise
        return _Pushed(result.head_sha, result.changed)

    async def _base_commit(self, work_item_id: str) -> str:
        async with self._factory() as session:
            row = await workspaces_repo.get(session, uuid.UUID(work_item_id))
        if row is None or row.released_at is not None or row.base_commit is None:
            raise PublishRefused("no_workspace", "the workspace is gone, so there is nothing to push")
        return row.base_commit

    async def _note_round(
        self, owner: str, name: str, number: int, spec: MergeRequestSpec, head_sha: str
    ) -> None:
        try:
            await self._api.comment(
                owner,
                name,
                number,
                f"Aegis pushed round {spec.round} to this branch (commit `{head_sha[:12]}`).",
            )
        except GitHubError as exc:
            logger.warning("could not comment on the pull request", extra={"context": {"status": exc.status}})

    async def _require_head(self, owner: str, name: str, pull: PullInfo, expected: str) -> None:
        if pull.head_sha == expected:
            return
        # the host computes the head of a new pull request a moment after the push: look once more
        again = await self._api.get_pull(owner, name, pull.number)
        if again.head_sha != expected:
            raise GitHubError(0, "the pull request head is not the commit that was pushed")
