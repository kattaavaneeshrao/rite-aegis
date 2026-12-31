"""A `SandboxClient` that gives clones of GitHub, GitLab, Bitbucket and Azure DevOps repositories a token (private repositories).

Stages call `fetch` with a token-less source. This wrapper looks up the repository named in the URL and adds a token scoped to
that one repository, which sandboxd passes to git through `GIT_ASKPASS` on that one command. A GitLab URL gets the
access token of that repository (`SDLC_GITLAB_TOKEN_<OWNER>_<NAME>` or `SDLC_GITLAB_TOKEN`; sandboxd sends it with the user
`oauth2`); a `bitbucket.org` URL the Bitbucket token (user `x-token-auth`), a `.../_git/...` URL the Azure DevOps PAT (user
`pat`). Everything else goes straight through. The token is never stored by this class.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence

from aegis_sdlc.integrations.code_hosts.bitbucket_api import WEB_URL as BITBUCKET_HOST_URL
from aegis_sdlc.integrations.code_hosts.github_api import GitHubApi
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import CodeHosts
from aegis_sdlc.sandbox.client import SandboxClient
from aegis_sdlc.sandbox.models import (
    ExecResult,
    FetchResult,
    FixtureSource,
    GitSource,
    PushRequest,
    PushResult,
    RunRequest,
    RunStatus,
    WorkspaceInfo,
)

_REPO_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?")
_GITLAB_REPO_URL = re.compile(
    r"(https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?)/([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*)/([A-Za-z0-9_.-]+?)(?:\.git)?"
)


class TokenedSandbox:
    """Wraps a `SandboxClient`; `fetch` of a GitHub source gets a one-repository installation token.

    Args:
        inner: The real client.
        api: The GitHub client that issues the tokens (None when only GitLab is configured).
        hosts: The code hosts, for the GitLab, Bitbucket and Azure tokens (None: those sources stay token-less).
    """

    def __init__(self, inner: SandboxClient, api: GitHubApi | None, hosts: CodeHosts | None = None) -> None:
        self._inner = inner
        self._api = api
        self._hosts = hosts

    async def fetch(self, workspace_id: uuid.UUID, source: GitSource | FixtureSource) -> FetchResult:
        """Clone with a token when the source is a GitHub repository the App is installed on.

        A repository without the App stays token-less (a public one still clones).
        """
        if isinstance(source, GitSource) and source.token is None:
            match = _REPO_URL.fullmatch(source.url)
            if match is not None and self._api is not None:
                token = await self._token_or_none(match.group(1), match.group(2))
                if token is not None:
                    source = source.model_copy(update={"token": token})
            elif match is None and self._hosts is not None:
                token = self._host_token_or_none(source.url)
                if token is not None:
                    source = source.model_copy(update={"token": token})
        return await self._inner.fetch(workspace_id, source)

    async def _token_or_none(self, owner: str, repo: str) -> str | None:
        assert self._api is not None
        try:
            return await self._api.installation_token(owner, repo)
        except PublishRefused:
            return None

    def _host_token_or_none(self, url: str) -> str | None:
        """The token of a GitLab, Bitbucket or Azure DevOps repository URL (the host tells which)."""
        found = _GITLAB_REPO_URL.fullmatch(url)
        if found is None or self._hosts is None:
            return None
        host, namespace, name = found.group(1).lower(), found.group(2), found.group(3)
        try:
            if host == BITBUCKET_HOST_URL:
                return self._hosts.bitbucket().token_for(namespace, name)
            if namespace.endswith("/_git"):
                # https://dev.azure.com/<org>/<project>/_git/<repo>
                return self._hosts.azure(host).token_for(namespace.removesuffix("/_git"), name)
            return self._hosts.gitlab(host).token_for(namespace, name)
        except (PublishRefused, ValueError):
            return None

    async def create_workspace(self, workspace_id: uuid.UUID) -> None:
        await self._inner.create_workspace(workspace_id)

    async def delete_workspace(self, workspace_id: uuid.UUID) -> None:
        await self._inner.delete_workspace(workspace_id)

    async def list_workspaces(self) -> list[WorkspaceInfo]:
        return await self._inner.list_workspaces()

    async def exec_tool(
        self,
        workspace_id: uuid.UUID,
        tool: str,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        timeout_s: int = 60,
    ) -> ExecResult:
        return await self._inner.exec_tool(workspace_id, tool, args, stdin=stdin, timeout_s=timeout_s)

    async def push(self, workspace_id: uuid.UUID, request: PushRequest) -> PushResult:
        return await self._inner.push(workspace_id, request)

    async def start_run(self, workspace_id: uuid.UUID, request: RunRequest) -> str:
        return await self._inner.start_run(workspace_id, request)

    async def get_run(self, run_id: str) -> RunStatus:
        return await self._inner.get_run(run_id)
