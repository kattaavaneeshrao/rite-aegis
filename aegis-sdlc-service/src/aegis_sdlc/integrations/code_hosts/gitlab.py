"""The GitLab implementation of `MergeRequestHost`: push the branch, open or update the merge request.

The same flow as `git.github.GitHubMergeRequests`, with the same refusals. The push happens in sandboxd, from the
workspace, with the access token in the environment of that one git command (`GIT_ASKPASS`, user `oauth2`); this class
only fetches the credentials and hands them over. The token is never put in a log line, an exception message or an
event, and never reaches the agents. Nothing here merges: the port has no merge method, and the target branch must be
protected (checked at every publish; `SDLC_GITLAB_REQUIRE_PROTECTED_BASE`).
"""

from __future__ import annotations

import logging
import re
import uuid

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.github import _footer, _Pushed, check_branch
from aegis_sdlc.integrations.code_hosts.github_api import GitHubError, PullInfo
from aegis_sdlc.integrations.code_hosts.gitlab_api import GitLabApi
from aegis_sdlc.integrations.code_hosts.port import MergeRequestRef, MergeRequestSpec, PublishRefused
from aegis_sdlc.repositories import workspaces as workspaces_repo
from aegis_sdlc.sandbox.client import SandboxClient, SandboxError
from aegis_sdlc.sandbox.models import PushRequest

logger = logging.getLogger(__name__)

_SEGMENT = re.compile(r"[A-Za-z0-9_.-]{1,255}")


def split_project(full_name: str) -> tuple[str, str]:
    """`group[/subgroup...]/project` as (namespace, project).

    Raises:
        PublishRefused: `bad_repository` when it has no namespace or a segment is not a plain path part.
    """
    owner, _, name = full_name.rpartition("/")
    parts = [*owner.split("/"), name] if owner else []
    if len(parts) < 2 or any(not _SEGMENT.fullmatch(p) or p in (".", "..") for p in parts):
        raise PublishRefused("bad_repository", "the repository must be group/project")
    return owner, name


class GitLabMergeRequests:
    """Publishes to GitLab with the access token of the project.

    Args:
        settings: Service settings (draft, author, protection rule).
        api: The GitLab client of this task and host.
        sandbox: The sandbox plane that pushes the branch.
        factory: Session factory (the base commit of the workspace is kept in the database).
    """

    def __init__(
        self,
        settings: Settings,
        api: GitLabApi,
        sandbox: SandboxClient,
        factory: async_sessionmaker[AsyncSession],
    ) -> None:
        self._settings = settings
        self._api = api
        self._sandbox = sandbox
        self._factory = factory

    @property
    def api(self) -> GitLabApi:
        """The GitLab client (the poller reads merge requests and CI through it)."""
        return self._api

    async def aclose(self) -> None:
        """Release the HTTP client."""
        await self._api.aclose()

    async def open_or_update(self, spec: MergeRequestSpec) -> MergeRequestRef:
        """Push the branch and open the merge request, or push a later round onto the open one.

        Raises:
            PublishRefused: The branch or project is not allowed, the token is missing or refused, the target branch is
                not protected, the remote branch is not the one this item published, or the merge request was closed.
            GitHubError: GitLab failed or is rate limiting (a `GitLabError`; the task retries the stage once).
        """
        owner, name = split_project(spec.repo_full_name)
        check_branch(spec.branch_name, spec.base_branch)
        if self._settings.gitlab_require_protected_base and not await self._api.branch_is_protected(
            owner, name, spec.base_branch
        ):
            raise PublishRefused(
                "base_not_protected",
                f"{spec.base_branch} is not a protected branch, so the token could push or merge into it; "
                "protect it first",
            )
        credentials = await self._api.clone_credentials(owner, name)
        pushed = await self._push(spec, credentials.url, credentials.token)
        branch_mr = await self._api.find_pull(owner, name, spec.branch_name)
        if branch_mr is not None and branch_mr.state != "open":
            raise PublishRefused("pull_request_closed", "the merge request of this branch is already closed")
        footer = _footer(spec)
        if branch_mr is None:
            merge_request = await self._api.create_pull(
                owner,
                name,
                title=spec.title,
                body=spec.body + footer,
                head=spec.branch_name,
                base=spec.base_branch,
                draft=self._settings.gitlab_draft_mr,
                labels=spec.labels,
            )
        else:
            merge_request = await self._api.update_pull(
                owner, name, branch_mr.number, title=spec.title, body=spec.body + footer
            )
            if pushed.changed:
                await self._note_round(owner, name, merge_request.number, spec, pushed.head_sha)
        await self._require_head(owner, name, merge_request, pushed.head_sha)
        return MergeRequestRef(
            branch=spec.branch_name,
            number=merge_request.number,
            url=merge_request.url,
            head_sha=pushed.head_sha,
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
            logger.warning(
                "could not comment on the merge request", extra={"context": {"status": exc.status}}
            )

    async def _require_head(self, owner: str, name: str, merge_request: PullInfo, expected: str) -> None:
        if merge_request.head_sha == expected:
            return
        # GitLab computes the head of a new merge request a moment after the push: look once more
        again = await self._api.get_pull(owner, name, merge_request.number)
        if again.head_sha != expected:
            raise GitHubError(0, "the merge request head is not the commit that was pushed")
