"""Azure DevOps Services REST 7.1 access (Azure Repos), with a personal access token.

A repository is `{organization}/{project}/{repo}`: **owner is `organization/project`, name is the repository**. So the full
name of a work item is `org/project/repo`, the API root is `{host}/{org}/{project}/_apis`, and the clone URL is
`{host}/{org}/{project}/_git/{repo}`. Project names with spaces are not supported (rename the project or use a mirror).

Token rules: a PAT with the scopes Code (Read & write) and Build (Read). It comes from the environment
(`SDLC_AZURE_DEVOPS_TOKEN_<OWNER>_<NAME>`, else the service-wide `SDLC_AZURE_DEVOPS_TOKEN`) and is sent only as HTTP Basic auth (`:PAT`, base64); the sandbox gets it for
the one git exec (`GIT_ASKPASS`, user `pat`). See `git.rest_host` for how it is kept out of logs and errors. Azure DevOps
answers a bad PAT with 203 and an HTML sign-in page as often as with 401: both are `token_invalid`.

Mapping notes:

- A pull request is a "pull", its `pullRequestId` the number. `merged` is status `completed`; the merge commit is
  `lastMergeCommit`; `abandoned` is closed. Labels are supported (tags of the pull request).
- CI for a commit is its commit statuses plus the newest build of each definition for that commit (a build counts when its
  source version is the commit, or it validated a pull request whose source commit it is). `partiallySucceeded` is red.
- Branch policies: the target branch counts as protected when an enabled, blocking policy applies to it.
  A PAT of a user who may bypass policies can still push: the account must not have that permission.
- Nothing here merges: there is no method for it (`SDLC_AZURE_DEVOPS_REQUIRE_BRANCH_POLICY`).
"""

from __future__ import annotations

import base64
import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote

import httpx

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.github_api import CheckRun, CiEvidence, CommitStatus, PullInfo
from aegis_sdlc.integrations.code_hosts.gitlab_api import (
    CloneCredentials,
    allowed_host_url,
    normalize_host_url,
)
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.rest_host import (
    BODY_SNIPPET,
    RestHost,
    RestHostError,
    RestHostNotFound,
    RestHostRateLimited,
    any_token_in_environment,
    env_name,
    snippet,
)

DEFAULT_HOST_URL = "https://dev.azure.com"
ENV_PREFIX = "SDLC_AZURE_DEVOPS_TOKEN"
GIT_USER = "pat"
API_VERSION = "7.1"
_SEGMENT = re.compile(r"[A-Za-z0-9_.-]{1,255}")
_TITLE_CHARS = 400
_BODY_CHARS = 4000
_BUILD_PAGE = 100
_BUILD_PAGES = 2
_REF = "refs/heads/"
_REVERT_POLLS = 15
_REVERT_FAILED = frozenset({"failed", "conflicts", "rejectedByPolicy", "abandoned"})
# commit status state -> the state names `git.ci` reads
_STATUS_STATE = {
    "succeeded": "success",
    "notApplicable": "success",
    "pending": "pending",
    "notSet": "pending",
    "failed": "failure",
    "error": "error",
}


class AzureDevOpsError(RestHostError):
    """An Azure DevOps call failed (status 0: it could not be reached). The message has no token in it."""

    label = "azure"


class AzureDevOpsNotFound(AzureDevOpsError, RestHostNotFound):
    """404 (also what Azure DevOps answers when the PAT may not see the repository)."""


class AzureDevOpsRateLimited(AzureDevOpsError, RestHostRateLimited):
    """429 that is not worth waiting out inside this call."""

    def __init__(self, status: int, retry_after: float) -> None:
        RestHostRateLimited.__init__(self, status, retry_after)


def token_env_name(owner: str, repo: str) -> str:
    """The environment variable that holds the PAT of one repository: `SDLC_AZURE_DEVOPS_TOKEN_<OWNER>_<NAME>`."""
    return env_name(ENV_PREFIX, owner, repo)


def azure_configured(settings: Settings, environ: Mapping[str, str] | None = None) -> bool:
    """True when an Azure DevOps token is set, service-wide or for any repository."""
    return any_token_in_environment(ENV_PREFIX, settings.azure_devops_token, environ)


def split_azure(full_name: str) -> tuple[str, str]:
    """`org/project/repo` as (`org/project`, `repo`).

    Raises:
        PublishRefused: `bad_repository` unless it is exactly three plain path parts.
    """
    parts = full_name.split("/")
    if len(parts) != 3 or any(not _SEGMENT.fullmatch(p) or p in (".", "..") for p in parts):
        raise PublishRefused("bad_repository", "the repository must be organization/project/repo")
    return f"{parts[0]}/{parts[1]}", parts[2]


def _basic(token: str) -> str:
    return base64.b64encode(f":{token}".encode()).decode()


class AzureDevOpsApi(RestHost):
    """The Azure DevOps calls the adapter needs. One instance per task and host: it holds an HTTP client.

    Args:
        settings: Service settings (token, timeouts, rate-limit patience).
        host_url: `https://dev.azure.com` (the default) or the host of the organizations.
        transport: An httpx transport; tests pass a mock.
        sleep: Awaitable sleep; tests pass a recorder.
        environ: Where per-repository tokens are read from; tests pass a dict.
        clock: Seconds since the epoch.
    """

    provider = "azure"
    supports_labels = True
    error_class = AzureDevOpsError
    not_found_class = AzureDevOpsNotFound
    rate_limited_class = AzureDevOpsRateLimited

    def __init__(
        self,
        settings: Settings,
        host_url: str = DEFAULT_HOST_URL,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Any] | None = None,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.host_url = allowed_host_url(
            normalize_host_url(host_url, DEFAULT_HOST_URL), DEFAULT_HOST_URL, settings.code_hosts
        )
        extra: dict[str, Any] = {}
        if sleep is not None:
            extra["sleep"] = sleep
        if clock is not None:
            extra["clock"] = clock
        super().__init__(settings, self.host_url, transport, environ=environ, **extra)
        self._repo_ids: dict[tuple[str, str], str] = {}

    @property
    def _timeout(self) -> float:
        return self.settings.azure_devops_http_timeout_seconds

    @property
    def _max_wait(self) -> int:
        return self.settings.azure_devops_rate_limit_max_wait_seconds

    def _service_token(self) -> str | None:
        token = self.settings.azure_devops_token
        return token.get_secret_value() if token is not None else None

    def _token_env(self, owner: str, repo: str) -> str:
        return token_env_name(owner, repo)

    def _auth_headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Basic {_basic(token)}"}

    def _is_unauthorized(self, response: httpx.Response) -> bool:
        return response.status_code in (401, 203)

    def _error_text(self, response: httpx.Response) -> str:
        return snippet(response, "message")[:BODY_SNIPPET]

    @staticmethod
    def _project(owner: str) -> str:
        """`/{org}/{project}`: Azure DevOps names the organization and project in the path."""
        org, _, project = owner.partition("/")
        return f"/{quote(org, safe='')}/{quote(project, safe='')}"

    def _git(self, owner: str, repo: str) -> str:
        return f"{self._project(owner)}/_apis/git/repositories/{quote(repo, safe='')}"

    @staticmethod
    def _params(extra: Mapping[str, str | int] | None = None, **named: str | int) -> dict[str, str | int]:
        return {"api-version": API_VERSION, **(extra or {}), **named}

    def web_url(self, owner: str, repo: str) -> str:
        """The clone URL: `{host}/{org}/{project}/_git/{repo}`."""
        return f"{self.host_url}{self._project(owner)}/_git/{repo}"

    # ---- repository and branches -----------------------------------------------------------------

    async def _repo_id(self, owner: str, repo: str) -> str:
        key = (owner, repo)
        if key not in self._repo_ids:
            data = await self._send(owner, repo, "GET", self._git(owner, repo), params=self._params())
            self._repo_ids[key] = str(data["id"])
        return self._repo_ids[key]

    async def clone_credentials(self, owner: str, repo: str) -> CloneCredentials:
        """The URL, user and PAT the sandbox clones and pushes with, after checking the PAT sees the repository.

        Raises:
            PublishRefused: `token_not_configured`, `token_invalid`, or `project_not_accessible` (404).
        """
        token = self.token_for(owner, repo)
        try:
            await self._repo_id(owner, repo)
        except AzureDevOpsNotFound:
            raise PublishRefused(
                "project_not_accessible",
                "the token cannot see the Azure DevOps repository (or it does not exist)",
            ) from None
        return CloneCredentials(url=self.web_url(owner, repo), username=GIT_USER, token=token)

    async def branch_is_protected(self, owner: str, repo: str, branch: str) -> bool:
        """Whether an enabled, blocking branch policy applies to the branch of this repository."""
        repo_id = await self._repo_id(owner, repo)
        ref = f"{_REF}{branch}"
        data = await self._send(
            owner,
            repo,
            "GET",
            f"{self._project(owner)}/_apis/policy/configurations",
            params=self._params(repositoryId=repo_id, refName=ref),
        )
        return any(
            _applies(policy, repo_id, ref) for policy in data.get("value", []) if isinstance(policy, Mapping)
        )

    async def branch_head(self, owner: str, repo: str, branch: str) -> str | None:
        """The commit a branch points at, or None when the repository has no such branch."""
        data = await self._send(
            owner,
            repo,
            "GET",
            f"{self._git(owner, repo)}/refs",
            params=self._params(filter=f"heads/{branch}"),
        )
        for ref in data.get("value", []):
            if isinstance(ref, Mapping) and ref.get("name") == f"{_REF}{branch}" and ref.get("objectId"):
                return str(ref["objectId"])
        return None

    # ---- pull requests ---------------------------------------------------------------------------

    def _info(self, owner: str, repo: str, data: Mapping[str, Any]) -> PullInfo:
        status = str(data.get("status", ""))
        merged = status == "completed"
        number = int(data["pullRequestId"])
        closer = data.get("closedBy") or {}
        head = (data.get("lastMergeSourceCommit") or {}).get("commitId")
        merge = (data.get("lastMergeCommit") or {}).get("commitId")
        source = str(data.get("sourceRefName", ""))
        target = str(data.get("targetRefName", ""))
        return PullInfo(
            number=number,
            url=f"{self.web_url(owner, repo)}/pullrequest/{number}",
            state="open" if status == "active" else "closed",
            merged=merged,
            merged_by=(str(closer.get("displayName") or closer.get("uniqueName") or "") or None)
            if merged
            else None,
            head_sha=str(head or ""),
            head_ref=source.removeprefix(_REF),
            head_repo=None if data.get("forkSource") else f"{owner}/{repo}",
            base_ref=target.removeprefix(_REF),
            draft=bool(data.get("isDraft")),
            merge_commit_sha=str(merge) if merged and merge else None,
        )

    async def find_pull(self, owner: str, repo: str, branch: str) -> PullInfo | None:
        """The newest pull request (any state) whose source branch is this branch of this repository."""
        data = await self._send(
            owner,
            repo,
            "GET",
            f"{self._git(owner, repo)}/pullrequests",
            params=self._params(
                {
                    "searchCriteria.sourceRefName": f"{_REF}{branch}",
                    "searchCriteria.status": "all",
                    "$top": 10,
                }
            ),
        )
        found = sorted(
            (p for p in data.get("value", []) if isinstance(p, Mapping) and not p.get("forkSource")),
            key=lambda p: str(p.get("creationDate", "")),
            reverse=True,
        )
        return self._info(owner, repo, found[0]) if found else None

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo:
        """One pull request with its status, head, merge commit and who closed it."""
        data = await self._send(
            owner, repo, "GET", f"{self._git(owner, repo)}/pullrequests/{number}", params=self._params()
        )
        return self._info(owner, repo, data)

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
        """Open a pull request from `head` into `base` (labels are tags; the source branch is deleted on completion)."""
        payload: dict[str, object] = {
            "sourceRefName": f"{_REF}{head}",
            "targetRefName": f"{_REF}{base}",
            "title": title[:_TITLE_CHARS],
            "description": body[:_BODY_CHARS],
            "isDraft": draft,
            "completionOptions": {"deleteSourceBranch": self.settings.azure_devops_delete_source_branch},
        }
        if labels:
            payload["labels"] = [{"name": label} for label in labels]
        data = await self._send(
            owner,
            repo,
            "POST",
            f"{self._git(owner, repo)}/pullrequests",
            params=self._params(),
            body=payload,
            expect=(200, 201),
        )
        return self._info(owner, repo, data)

    async def update_pull(self, owner: str, repo: str, number: int, *, title: str, body: str) -> PullInfo:
        """Change the title and description of an active pull request (a later round updated the text)."""
        data = await self._send(
            owner,
            repo,
            "PATCH",
            f"{self._git(owner, repo)}/pullrequests/{number}",
            params=self._params(),
            body={"title": title[:_TITLE_CHARS], "description": body[:_BODY_CHARS]},
        )
        return self._info(owner, repo, data)

    async def revert_pull(
        self, owner: str, repo: str, number: int, *, title: str, body: str, draft: bool
    ) -> PullInfo:
        """Open a pull request that reverts a completed one: the revert API makes the branch, then the pull request.

        Raises:
            PublishRefused: `revert_not_supported` when the pull request is not completed or the revert does not
                complete (a conflict with later changes, or a branch policy).
            AzureDevOpsError: Azure DevOps failed.
        """
        pull = await self.get_pull(owner, repo, number)
        if not pull.merged:
            raise PublishRefused(
                "revert_not_supported", "the pull request is not completed, so there is nothing to revert"
            )
        branch = f"aegis/revert-{number}"
        started = await self._send(
            owner,
            repo,
            "POST",
            f"{self._git(owner, repo)}/reverts",
            params=self._params(),
            body={
                "generatedRefName": f"{_REF}{branch}",
                "ontoRefName": f"{_REF}{pull.base_ref}",
                "source": {"pullRequestId": number},
            },
            expect=(200, 201, 202),
        )
        revert_id = started.get("revertId") if isinstance(started, Mapping) else None
        status = str(started.get("status", "")) if isinstance(started, Mapping) else ""
        for _ in range(_REVERT_POLLS):
            if status == "completed":
                break
            if status in _REVERT_FAILED or revert_id is None:
                raise PublishRefused(
                    "revert_not_supported", f"Azure DevOps could not revert the pull request ({status})"
                )
            await self.sleep(1.0)
            current = await self._send(
                owner, repo, "GET", f"{self._git(owner, repo)}/reverts/{revert_id}", params=self._params()
            )
            status = str(current.get("status", "")) if isinstance(current, Mapping) else ""
        if status != "completed":
            raise PublishRefused(
                "revert_not_supported", f"Azure DevOps did not finish the revert ({status or 'unknown'})"
            )
        return await self.create_pull(
            owner, repo, title=title, body=body, head=branch, base=pull.base_ref, draft=draft
        )

    async def add_labels(self, owner: str, repo: str, number: int, labels: tuple[str, ...]) -> None:
        """Add labels (tags) to a pull request; the ones it has stay."""
        for label in labels:
            await self._send(
                owner,
                repo,
                "POST",
                f"{self._git(owner, repo)}/pullrequests/{number}/labels",
                params=self._params(),
                body={"name": label},
                expect=(200, 201),
            )

    async def comment(self, owner: str, repo: str, number: int, text: str) -> None:
        """Add a comment thread (one text comment) to a pull request."""
        await self._send(
            owner,
            repo,
            "POST",
            f"{self._git(owner, repo)}/pullrequests/{number}/threads",
            params=self._params(),
            body={
                "comments": [{"parentCommentId": 0, "content": text[:_BODY_CHARS], "commentType": 1}],
                "status": "closed",
            },
            expect=(200, 201),
        )

    # ---- CI --------------------------------------------------------------------------------------

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence:
        """The commit statuses and the newest build of each definition for a commit, as `git.ci.summarize` reads them."""
        sha_path = quote(sha, safe="")
        statuses = await self._send(
            owner,
            repo,
            "GET",
            f"{self._git(owner, repo)}/commits/{sha_path}/statuses",
            params=self._params(latestOnly="true"),
        )
        repo_id = await self._repo_id(owner, repo)
        builds: list[Mapping[str, Any]] = []
        token: str | None = None
        for _ in range(_BUILD_PAGES):
            extra: dict[str, str | int] = {
                "repositoryId": repo_id,
                "repositoryType": "TfsGit",
                "queryOrder": "queueTimeDescending",
                "$top": _BUILD_PAGE,
            }
            if token:
                extra["continuationToken"] = token
            response = await self._send(
                owner,
                repo,
                "GET",
                f"{self._project(owner)}/_apis/build/builds",
                params=self._params(extra),
                raw_response=True,
            )
            page = response.json().get("value", []) if response.content else []
            builds += [b for b in page if isinstance(b, Mapping)]
            token = response.headers.get("x-ms-continuationtoken")
            if not token:
                break
        newest: dict[str, Mapping[str, Any]] = {}
        for build in builds:
            if _build_is_for(build, sha):
                newest.setdefault(str((build.get("definition") or {}).get("id", build.get("id"))), build)
        return CiEvidence(
            check_runs=tuple(_build_run(b) for b in newest.values()),
            statuses=tuple(
                CommitStatus(_status_name(s), _STATUS_STATE.get(str(s.get("state", "")), "pending"))
                for s in statuses.get("value", [])
                if isinstance(s, Mapping)
            ),
        )


def _status_name(status: Mapping[str, Any]) -> str:
    context = status.get("context") or {}
    genre, name = context.get("genre"), context.get("name")
    return f"{genre}/{name}" if genre and name else str(name or status.get("description") or "status")


def _build_is_for(build: Mapping[str, Any], sha: str) -> bool:
    trigger = build.get("triggerInfo") or {}
    sha = sha.lower()
    return (
        str(build.get("sourceVersion", "")).lower() == sha
        or str(trigger.get("pr.sourceSha", "")).lower() == sha
    )


def _build_run(build: Mapping[str, Any]) -> CheckRun:
    name = str(build.get("buildNumber") or build.get("id") or "?")
    name = f"build {(build.get('definition') or {}).get('name', '')} {name}".replace("  ", " ")
    if str(build.get("status", "")) != "completed":
        return CheckRun(name, "in_progress", None)
    result = str(build.get("result", ""))
    return CheckRun(name, "completed", "success" if result == "succeeded" else (result or "failure"))


def _applies(policy: Mapping[str, Any], repo_id: str, ref: str) -> bool:
    """Whether an enabled, blocking policy has a scope that covers this repository and branch."""
    if not policy.get("isEnabled") or policy.get("isDeleted") or not policy.get("isBlocking"):
        return False
    scopes = (policy.get("settings") or {}).get("scope") or []
    for scope in scopes:
        if not isinstance(scope, Mapping):
            continue
        scope_repo = scope.get("repositoryId")
        if scope_repo is not None and str(scope_repo).lower() != repo_id.lower():
            continue
        scope_ref = scope.get("refName")
        if scope_ref is None:
            return True
        if str(scope.get("matchKind", "Exact")).lower() == "prefix":
            if ref.startswith(str(scope_ref)):
                return True
        elif str(scope_ref) == ref:
            return True
    return False
