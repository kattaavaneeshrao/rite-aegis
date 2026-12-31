"""The GitHub implementation of `MergeRequestHost` (story 08b): push the branch, open or update the pull request.

The push happens in sandboxd, from the workspace, with the installation token in the environment of that one git command
(see `sandbox.service.SandboxService.push`); this class only fetches the token and hands it over. The token is never put
in a log line, an exception message or an event, and never reaches the agents. Nothing here merges: the port has no merge
method, and the base branch must be protected (checked at every publish) so that the token could not merge either.
"""

from __future__ import annotations

import logging
import re
import uuid

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.github_api import GitHubApi, GitHubError, PullInfo
from aegis_sdlc.integrations.code_hosts.port import MergeRequestRef, MergeRequestSpec, PublishRefused
from aegis_sdlc.models.tables import Repository
from aegis_sdlc.repositories import workspaces as workspaces_repo
from aegis_sdlc.sandbox.client import SandboxClient, SandboxError
from aegis_sdlc.sandbox.models import PushRequest

logger = logging.getLogger(__name__)

BRANCH_PREFIX = "aegis/"
# never a branch we publish to, whatever a work item says (the base branch is checked as well)
_RESERVED_BRANCHES = frozenset({"main", "master", "develop", "development", "trunk", "production", "release"})
_REPO_PART = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_UNSAFE_ID = re.compile(r"[^A-Za-z0-9._:/-]")
GITHUB_HOST_URL = "https://github.com"


def split_repo(full_name: str) -> tuple[str, str]:
    """`owner/name` as two parts.

    Raises:
        PublishRefused: `bad_repository` when it is not `owner/name`.
    """
    owner, _, name = full_name.partition("/")
    if (
        not _REPO_PART.fullmatch(owner)
        or not _REPO_PART.fullmatch(name)
        or owner in (".", "..")
        or name in (".", "..")
    ):
        raise PublishRefused("bad_repository", "the repository must be owner/name")
    return owner, name


def check_branch(branch: str, base_branch: str) -> None:
    """Refuse a branch this service must never push to.

    Raises:
        PublishRefused: `branch_not_allowed` unless the branch is a new-style `aegis/...` branch that is not the base
            branch or a conventional protected one.
    """
    if (
        not branch.startswith(BRANCH_PREFIX)
        or branch == base_branch
        or branch.lower() in _RESERVED_BRANCHES
        or ".." in branch
        or branch.endswith(("/", ".lock"))
    ):
        raise PublishRefused(
            "branch_not_allowed", "branches are published under aegis/ and never to the base branch"
        )


def _footer(spec: MergeRequestSpec) -> str:
    incident = _UNSAFE_ID.sub("", spec.incident_id)[:80]
    return f"\n\n---\nAegis incident `{incident}` | work item `{spec.work_item_id}` | round {spec.round}"


class GitHubMergeRequests:
    """Publishes to GitHub through the App's installation on the repository.

    Args:
        settings: Service settings (draft, labels, author, protection rule).
        api: The GitHub client of this task.
        sandbox: The sandbox plane that pushes the branch.
        factory: Session factory (the base commit and the installation id are kept in the database).
    """

    def __init__(
        self,
        settings: Settings,
        api: GitHubApi,
        sandbox: SandboxClient,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self._settings = settings
        self._api = api
        self._sandbox = sandbox
        self._factory = factory

    @property
    def api(self) -> GitHubApi:
        """The GitHub client (the sync and the poller read pull requests and CI through it)."""
        return self._api

    async def aclose(self) -> None:
        """Release the HTTP client."""
        await self._api.aclose()

    async def open_or_update(self, spec: MergeRequestSpec) -> MergeRequestRef:
        """Push the branch and open the pull request, or push a later round onto the open one.

        Raises:
            PublishRefused: The branch or repository is not allowed, the App is not installed, the base branch is not
                protected, the remote branch is not the one this item published, or the pull request was closed.
            GitHubError: GitHub failed or is rate limiting (the task retries the stage once).
        """
        owner, name = split_repo(spec.repo_full_name)
        check_branch(spec.branch_name, spec.base_branch)
        await self._require_protected_base(owner, name, spec.base_branch)
        token = await self._api.installation_token(owner, name)
        await self._remember_installation(owner, name)
        pushed = await self._push(spec, owner, name, token)
        branch_pr = await self._api.find_pull(owner, name, spec.branch_name)
        if branch_pr is not None and branch_pr.state != "open":
            raise PublishRefused("pull_request_closed", "the pull request of this branch is already closed")
        footer = _footer(spec)
        if branch_pr is None:
            pull = await self._api.create_pull(
                owner,
                name,
                title=spec.title,
                body=spec.body + footer,
                head=spec.branch_name,
                base=spec.base_branch,
                draft=self._settings.github_draft_pr,
            )
            await self._label(owner, name, pull.number, spec.labels)
        else:
            pull = await self._api.update_pull(
                owner, name, branch_pr.number, title=spec.title, body=spec.body + footer
            )
            if pushed.changed:
                await self._note_round(owner, name, pull.number, spec, pushed.head_sha)
        await self._require_head(owner, name, pull, pushed.head_sha)
        return MergeRequestRef(
            branch=spec.branch_name, number=pull.number, url=pull.url, head_sha=pushed.head_sha
        )

    async def _require_protected_base(self, owner: str, name: str, base_branch: str) -> None:
        if not self._settings.github_require_protected_base:
            return
        if not await self._api.branch_is_protected(owner, name, base_branch):
            raise PublishRefused(
                "base_not_protected",
                f"{base_branch} has no branch protection, so the token could merge into it; protect it first",
            )

    async def _push(self, spec: MergeRequestSpec, owner: str, name: str, token: str) -> _Pushed:
        if not spec.paths:
            raise PublishRefused("empty_change", "no changed files to push")
        base_commit = await self._base_commit(spec.work_item_id)
        try:
            result = await self._sandbox.push(
                uuid.UUID(spec.work_item_id),
                PushRequest(
                    url=f"{GITHUB_HOST_URL}/{owner}/{name}",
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

    async def _remember_installation(self, owner: str, name: str) -> None:
        installation = await self._api.installation_id(owner, name)
        async with self._factory() as session, session.begin():
            await session.execute(
                sa.update(Repository)
                .where(
                    Repository.host == "github",
                    Repository.provider == "github",
                    sa.func.lower(Repository.owner) == owner.lower(),
                    sa.func.lower(Repository.name) == name.lower(),
                    Repository.installation_id.is_(None),
                )
                .values(installation_id=installation)
            )

    async def _label(self, owner: str, name: str, number: int, labels: tuple[str, ...]) -> None:
        try:
            await self._api.add_labels(owner, name, number, labels)
        except GitHubError as exc:
            # a label that cannot be set is not worth failing a published pull request for
            logger.warning("could not label the pull request", extra={"context": {"status": exc.status}})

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
        # GitHub can lag a moment behind the push: look once more before calling it a mismatch
        again = await self._api.get_pull(owner, name, pull.number)
        if again.head_sha != expected:
            raise GitHubError(0, "the pull request head is not the commit that was pushed")


class _Pushed:
    """The branch tip after the push, and whether the push made a new commit."""

    __slots__ = ("changed", "head_sha")

    def __init__(self, head_sha: str, changed: bool) -> None:
        self.head_sha = head_sha
        self.changed = changed
