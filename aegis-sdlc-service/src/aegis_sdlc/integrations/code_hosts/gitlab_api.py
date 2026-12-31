"""GitLab REST v4 access: the calls the service makes to a GitLab project, with a project or group access token.

Token rules (the same as for GitHub, adapted to what GitLab has):

- The token is an access token of the project or its group with the scopes `api`, `read_repository` and
  `write_repository`. It comes from the environment (`SDLC_GITLAB_TOKEN_<OWNER>_<NAME>`, else the service-wide
  `SDLC_GITLAB_TOKEN`) and is sent only as the `PRIVATE-TOKEN` header. GitLab tokens are long-lived, so there is no
  short-lived minting here: the lifetime is whatever the token was created with, and a short expiry is advised.
- The token is never put in a log line, an exception message, an event or a repr: error text is cut and has the token
  removed. The sandbox gets it only as `CloneCredentials` for the one git exec (`GIT_ASKPASS`, user `oauth2`).
- Nothing here merges. There is no method for it, and the target branch must be protected (checked at every publish).
- There are no GitLab webhooks in this version: the poller (`git.sync.poll_pull_requests`) reads merge request state and
  CI for every watched merge request.

The result types are the ones the GitHub client uses (`PullInfo`, `CiEvidence`), so `git.ci.summarize` and
`git.sync` read GitLab without knowing the host. A merge request is a "pull" here, its `iid` the number.
Errors subclass the GitHub error family on purpose: the poller, the tasks and the stages already handle that family.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.github_api import (
    CheckRun,
    CiEvidence,
    CommitStatus,
    GitHubError,
    GitHubNotFound,
    GitHubRateLimited,
    PullInfo,
)
from aegis_sdlc.integrations.code_hosts.port import PublishRefused

logger = logging.getLogger(__name__)

DEFAULT_HOST_URL = "https://gitlab.com"
_PAGE_SIZE = 100
_MAX_PAGES = 10
_BODY_SNIPPET = 200
_RETRIES = 2
_TITLE_CHARS = 255
_BODY_CHARS = 1_000_000
_DRAFT_PREFIX = "Draft: "
_NON_ENV = "".join(chr(c) for c in range(128) if not chr(c).isalnum())

# GitLab pipeline status -> (GitHub-style status, conclusion)
_PIPELINE_RUNNING = frozenset(
    {
        "created",
        "waiting_for_resource",
        "preparing",
        "pending",
        "running",
        "scheduled",
        "manual",
        "waiting_for_callback",
    }
)
_PIPELINE_PASSING = frozenset({"success", "skipped"})
# commit status (job) state -> the state names `git.ci` reads
_STATUS_STATE = {
    "pending": "pending",
    "running": "pending",
    "created": "pending",
    "scheduled": "pending",
    "preparing": "pending",
    "waiting_for_resource": "pending",
    "manual": "pending",
    "success": "success",
    "skipped": "success",
    "failed": "failure",
    "canceled": "error",
    "canceling": "error",
}


class GitLabError(GitHubError):
    """A GitLab call failed.

    Args:
        status: The HTTP status (0 when GitLab could not be reached).
        message: Safe to log: no token, header or request body in it.
    """

    def __init__(self, status: int, message: str) -> None:
        Exception.__init__(self, f"gitlab {status}: {message}")
        self.status = status
        self.message = message


class GitLabNotFound(GitLabError, GitHubNotFound):
    """404 (also what GitLab answers when the token may not see the project)."""


class GitLabRateLimited(GitLabError, GitHubRateLimited):
    """429 that is not worth waiting out inside this call.

    Args:
        retry_after: Seconds until GitLab allows the call again.
    """

    def __init__(self, status: int, retry_after: float) -> None:
        GitLabError.__init__(self, status, f"rate limited, retry after {retry_after:.0f}s")
        self.retry_after = retry_after


def token_env_name(owner: str, repo: str) -> str:
    """The environment variable that holds the token of one repository: `SDLC_GITLAB_TOKEN_<OWNER>_<NAME>`."""
    table = str.maketrans(dict.fromkeys(_NON_ENV, "_"))
    return f"SDLC_GITLAB_TOKEN_{owner.translate(table).upper()}_{repo.translate(table).upper()}"


def gitlab_configured(settings: Settings, environ: Mapping[str, str] | None = None) -> bool:
    """True when a GitLab token is set, service-wide or for any repository (`SDLC_GITLAB_TOKEN_*`)."""
    if settings.gitlab_token is not None:
        return True
    env = os.environ if environ is None else environ
    return any(key.startswith("SDLC_GITLAB_TOKEN_") and env[key].strip() for key in env)


def normalize_host_url(value: str | None, default: str = DEFAULT_HOST_URL) -> str:
    """`default` (`https://gitlab.com`) when unset, else the URL without a trailing slash.

    Raises:
        ValueError: It is not an https URL of a host alone (no credentials, path, query or fragment): the host gets
            the service's token, so never over plain http.
    """
    if value is None or not value.strip():
        return default
    parts = urlsplit(value.strip())
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise ValueError("host URL must be https://<host>[:port] with no credentials or path")
    return f"{parts.scheme}://{parts.netloc}".lower()


def allowed_host_url(url: str, default: str, listed: Collection[str]) -> str:
    """The normalized host URL when it is the provider's own host or one an operator listed (`SDLC_CODE_HOST_URLS`).

    The host gets the service's token (API calls, clone and push), so a client cannot name a host of its choosing.

    Raises:
        ValueError: The host is not allowed.
    """
    if url != default and url not in listed:
        raise ValueError(
            f"{url} is not an allowed code host (an operator lists self-managed hosts in SDLC_CODE_HOST_URLS)"
        )
    return url


@dataclass(frozen=True)
class CloneCredentials:
    """What the sandbox needs to clone and push one repository. The token must never be logged."""

    url: str
    username: str
    token: str = field(repr=False)


@dataclass
class GitLabApi:
    """The GitLab REST calls the adapter needs. One instance per task and host: it holds an HTTP client.

    Args:
        settings: Service settings (token, timeouts, rate-limit patience).
        host_url: The GitLab host, `https://gitlab.com` or a self-managed `https://<host>`.
        transport: An httpx transport; tests pass a mock.
        sleep: Awaitable sleep; tests pass a recorder.
        environ: Where per-repository tokens are read from; tests pass a dict.
        clock: Seconds since the epoch, to turn `RateLimit-Reset` into a wait.
    """

    settings: Settings
    host_url: str = DEFAULT_HOST_URL
    transport: httpx.AsyncBaseTransport | None = None
    sleep: Callable[[float], Any] = asyncio.sleep
    environ: Mapping[str, str] = field(default_factory=lambda: os.environ)
    clock: Callable[[], float] = time.time
    provider: str = field(default="gitlab", init=False)
    _http: httpx.AsyncClient | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        self.host_url = allowed_host_url(
            normalize_host_url(self.host_url), DEFAULT_HOST_URL, self.settings.code_hosts
        )

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=f"{self.host_url}/api/v4",
                timeout=self.settings.gitlab_http_timeout_seconds,
                transport=self.transport,
                headers={"Accept": "application/json", "User-Agent": "aegis-sdlc"},
            )
        return self._http

    async def aclose(self) -> None:
        """Release the connection pool."""
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    # ---- token -----------------------------------------------------------------------------------

    def token_for(self, owner: str, repo: str) -> str:
        """The access token for this repository: its own environment variable, else the service-wide one.

        Raises:
            PublishRefused: `token_not_configured` when neither is set.
        """
        specific = self.environ.get(token_env_name(owner, repo), "").strip()
        if specific:
            return specific
        if self.settings.gitlab_token is not None:
            return self.settings.gitlab_token.get_secret_value()
        raise PublishRefused(
            "token_not_configured",
            f"set {token_env_name(owner, repo)} or SDLC_GITLAB_TOKEN to a GitLab access token",
        )

    def _redact(self, text: str, token: str) -> str:
        return text.replace(token, "[redacted]") if token else text

    # ---- transport -------------------------------------------------------------------------------

    async def _send(
        self,
        owner: str,
        repo: str,
        method: str,
        path: str,
        *,
        body: Mapping[str, object] | None = None,
        params: Mapping[str, str | int] | None = None,
        expect: tuple[int, ...] = (200,),
        missing_ok: bool = False,
    ) -> Any:
        """One call with the rate-limit rules: wait out a short limit, otherwise raise `GitLabRateLimited`.

        Raises:
            PublishRefused: `token_not_configured`, or `token_invalid` when GitLab answers 401.
        """
        token = self.token_for(owner, repo)
        attempts = 0
        while True:
            try:
                response = await self._client().request(
                    method, path, json=body, params=params, headers={"PRIVATE-TOKEN": token}
                )
            except httpx.HTTPError as exc:
                if method == "GET" and attempts < _RETRIES:
                    attempts += 1
                    await self.sleep(float(attempts))
                    continue
                raise GitLabError(0, f"GitLab is not reachable ({type(exc).__name__})") from None
            if response.status_code in expect:
                return response.json() if response.content else None
            if response.status_code == 401:
                raise PublishRefused("token_invalid", "GitLab refused the access token (401)")
            if response.status_code == 429:
                wait = self._rate_limit_wait(response)
                if wait <= self.settings.gitlab_rate_limit_max_wait_seconds and attempts < _RETRIES:
                    attempts += 1
                    logger.warning("gitlab rate limit, waiting", extra={"context": {"seconds": wait}})
                    await self.sleep(wait)
                    continue
                raise GitLabRateLimited(429, wait)
            if response.status_code >= 500 and method == "GET" and attempts < _RETRIES:
                attempts += 1
                await self.sleep(float(attempts))
                continue
            snippet = self._redact(_snippet(response), token)
            if response.status_code == 404:
                if missing_ok:
                    return None
                raise GitLabNotFound(404, snippet)
            raise GitLabError(response.status_code, snippet)

    def _rate_limit_wait(self, response: httpx.Response) -> float:
        retry_after = response.headers.get("retry-after")
        if retry_after is not None:
            try:
                return max(float(retry_after), 1.0)
            except ValueError:
                return 60.0
        reset = response.headers.get("ratelimit-reset")
        if reset is not None and reset.isdigit():
            return max(float(reset) - self.clock(), 1.0)
        return 60.0

    @staticmethod
    def _project(owner: str, repo: str) -> str:
        """`/projects/<owner%2Frepo>`: the project by its full path (a group may have subgroups)."""
        return f"/projects/{quote(f'{owner}/{repo}', safe='')}"

    # ---- project and branches --------------------------------------------------------------------

    async def clone_credentials(self, owner: str, repo: str) -> CloneCredentials:
        """The URL, user and token the sandbox clones and pushes with, after checking the token sees the project.

        Raises:
            PublishRefused: `token_not_configured`, `token_invalid`, or `project_not_accessible` (404).
        """
        token = self.token_for(owner, repo)
        try:
            await self._send(owner, repo, "GET", self._project(owner, repo))
        except GitLabNotFound:
            raise PublishRefused(
                "project_not_accessible", "the token cannot see the GitLab project (or it does not exist)"
            ) from None
        return CloneCredentials(url=f"{self.host_url}/{owner}/{repo}", username="oauth2", token=token)

    async def branch_is_protected(self, owner: str, repo: str, branch: str) -> bool:
        """Whether the branch is a protected branch of the project (404 means it is not)."""
        data = await self._send(
            owner,
            repo,
            "GET",
            f"{self._project(owner, repo)}/protected_branches/{quote(branch, safe='')}",
            missing_ok=True,
        )
        return data is not None

    async def branch_head(self, owner: str, repo: str, branch: str) -> str | None:
        """The commit a branch points at, or None when the project has no such branch."""
        data = await self._send(
            owner,
            repo,
            "GET",
            f"{self._project(owner, repo)}/repository/branches/{quote(branch, safe='')}",
            missing_ok=True,
        )
        commit = data.get("commit") if isinstance(data, Mapping) else None
        sha = commit.get("id") if isinstance(commit, Mapping) else None
        return str(sha) if sha else None

    # ---- merge requests --------------------------------------------------------------------------

    async def find_pull(self, owner: str, repo: str, branch: str) -> PullInfo | None:
        """The newest merge request (any state) whose source branch is this branch of this project."""
        data = await self._send(
            owner,
            repo,
            "GET",
            f"{self._project(owner, repo)}/merge_requests",
            params={
                "source_branch": branch,
                "state": "all",
                "order_by": "created_at",
                "sort": "desc",
                "per_page": 5,
            },
        )
        found = [
            item
            for item in data
            if isinstance(item, Mapping) and item.get("source_project_id") == item.get("target_project_id")
        ]
        return _merge_request(found[0], f"{owner}/{repo}") if found else None

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo:
        """One merge request, with its merged state and merge commit."""
        data = await self._send(owner, repo, "GET", f"{self._project(owner, repo)}/merge_requests/{number}")
        return _merge_request(data, f"{owner}/{repo}")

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
        """Open a merge request from `head` into `base`; GitLab removes the source branch once it is merged."""
        payload: dict[str, object] = {
            "source_branch": head,
            "target_branch": base,
            "title": _title(title, draft)[:_TITLE_CHARS],
            "description": body[:_BODY_CHARS],
            "remove_source_branch": self.settings.gitlab_remove_source_branch,
        }
        if labels:
            payload["labels"] = ",".join(labels)
        data = await self._send(
            owner, repo, "POST", f"{self._project(owner, repo)}/merge_requests", body=payload, expect=(201,)
        )
        return _merge_request(data, f"{owner}/{repo}")

    async def update_pull(self, owner: str, repo: str, number: int, *, title: str, body: str) -> PullInfo:
        """Change the title and description of an open merge request (a later round updated the text)."""
        data = await self._send(
            owner,
            repo,
            "PUT",
            f"{self._project(owner, repo)}/merge_requests/{number}",
            body={"title": title[:_TITLE_CHARS], "description": body[:_BODY_CHARS]},
        )
        return _merge_request(data, f"{owner}/{repo}")

    async def revert_pull(
        self, owner: str, repo: str, number: int, *, title: str, body: str, draft: bool
    ) -> PullInfo:
        """Open a merge request that reverts a merged one: a new branch from the target, GitLab's revert of the merge
        commit onto it, then the merge request. Nothing is merged.

        Raises:
            PublishRefused: `revert_not_supported` when the merge request is not merged or GitLab cannot revert it
                (a conflict with later changes); `revert_branch_exists` when the revert branch is already there.
            GitLabError: GitLab failed.
        """
        pull = await self.get_pull(owner, repo, number)
        if not pull.merged or not pull.merge_commit_sha:
            raise PublishRefused(
                "revert_not_supported", "the merge request is not merged, so there is nothing to revert"
            )
        branch = f"aegis/revert-{number}-{pull.merge_commit_sha[:8]}"
        project = self._project(owner, repo)
        try:
            await self._send(
                owner,
                repo,
                "POST",
                f"{project}/repository/branches",
                params={"branch": branch, "ref": pull.base_ref},
                expect=(201,),
            )
        except GitLabError as exc:
            if exc.status == 400:
                raise PublishRefused("revert_branch_exists", "the revert branch already exists") from None
            raise
        try:
            await self._send(
                owner,
                repo,
                "POST",
                f"{project}/repository/commits/{quote(pull.merge_commit_sha, safe='')}/revert",
                body={"branch": branch},
                expect=(201,),
            )
            return await self.create_pull(
                owner, repo, title=title, body=body, head=branch, base=pull.base_ref, draft=draft
            )
        except GitLabError as exc:
            await self._drop_branch(owner, repo, branch)
            if exc.status in (400, 409):
                raise PublishRefused(
                    "revert_not_supported", f"GitLab could not revert the merge commit: {exc.message}"
                ) from None
            raise

    async def _drop_branch(self, owner: str, repo: str, branch: str) -> None:
        try:
            await self._send(
                owner,
                repo,
                "DELETE",
                f"{self._project(owner, repo)}/repository/branches/{quote(branch, safe='')}",
                expect=(204,),
                missing_ok=True,
            )
        except GitLabError:
            logger.warning("could not remove the revert branch", extra={"context": {"branch": branch}})

    async def add_labels(self, owner: str, repo: str, number: int, labels: tuple[str, ...]) -> None:
        """Add labels to a merge request (the ones it has stay)."""
        if labels:
            await self._send(
                owner,
                repo,
                "PUT",
                f"{self._project(owner, repo)}/merge_requests/{number}",
                body={"add_labels": ",".join(labels)},
            )

    async def comment(self, owner: str, repo: str, number: int, text: str) -> None:
        """Add a note to a merge request."""
        await self._send(
            owner,
            repo,
            "POST",
            f"{self._project(owner, repo)}/merge_requests/{number}/notes",
            body={"body": text[:_BODY_CHARS]},
            expect=(201,),
        )

    # ---- CI --------------------------------------------------------------------------------------

    async def _all_pages(
        self, owner: str, repo: str, path: str, params: Mapping[str, str | int]
    ) -> tuple[list[Mapping[str, Any]], bool]:
        """Every item of a paged list, and whether it was read to its end (a failure on page 2 must not read green)."""
        items: list[Mapping[str, Any]] = []
        for page in range(1, _MAX_PAGES + 1):
            data = await self._send(
                owner, repo, "GET", path, params={**params, "per_page": _PAGE_SIZE, "page": page}
            )
            batch = [entry for entry in data if isinstance(entry, Mapping)]
            items += batch
            if len(batch) < _PAGE_SIZE:
                return items, True
        return items, False

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence:
        """The pipelines and commit statuses of a commit, in the form `git.ci.summarize` reads.

        The newest pipeline of each source counts (a retry makes a newer one); commit statuses are the latest per job.
        """
        project = self._project(owner, repo)
        pipelines, pipelines_done = await self._all_pages(
            owner, repo, f"{project}/pipelines", {"sha": sha, "order_by": "id", "sort": "desc"}
        )
        statuses, statuses_done = await self._all_pages(
            owner, repo, f"{project}/repository/commits/{quote(sha, safe='')}/statuses", {"all": "false"}
        )
        newest: dict[str, Mapping[str, Any]] = {}
        for pipeline in pipelines:
            newest.setdefault(str(pipeline.get("source", "")), pipeline)
        runs = [_pipeline_run(p) for p in newest.values()]
        if not (pipelines_done and statuses_done):
            logger.warning(
                "ci evidence for %s/%s@%s has more than %d pages", owner, repo, sha[:12], _MAX_PAGES
            )
            runs.append(CheckRun("aegis: more CI results than were read", "in_progress", None))
        return CiEvidence(
            check_runs=tuple(runs),
            statuses=tuple(
                CommitStatus(str(s.get("name", "")), _STATUS_STATE.get(str(s.get("status", "")), "pending"))
                for s in statuses
            ),
        )


def _title(title: str, draft: bool) -> str:
    return f"{_DRAFT_PREFIX}{title}" if draft and not title.startswith(_DRAFT_PREFIX) else title


def _pipeline_run(pipeline: Mapping[str, Any]) -> CheckRun:
    status = str(pipeline.get("status", ""))
    name = f"pipeline #{pipeline.get('id', '?')}"
    if status in _PIPELINE_RUNNING:
        return CheckRun(name, "in_progress", None)
    if status in _PIPELINE_PASSING:
        return CheckRun(name, "completed", "success" if status == "success" else "skipped")
    return CheckRun(name, "completed", "failure" if status == "failed" else status or "failure")


def _snippet(response: httpx.Response) -> str:
    try:
        body = response.json()
        message = body.get("message") or body.get("error") or ""
        message = str(message)
    except (ValueError, AttributeError):
        message = ""
    return message[:_BODY_SNIPPET] or f"status {response.status_code}"


def _merge_request(data: Mapping[str, Any], project_path: str) -> PullInfo:
    """A merge request as a `PullInfo`. `merged` is state `merged`; any other non-open state is `closed`."""
    state = str(data.get("state", ""))
    merged = state == "merged"
    head_sha = str(data.get("sha") or (data.get("diff_refs") or {}).get("head_sha") or "")
    merge_sha = data.get("merge_commit_sha") or data.get("squash_commit_sha")
    if merged and not merge_sha:
        # a fast-forward merge makes no merge commit: the branch tip is what landed on the target branch
        merge_sha = head_sha or None
    merged_by = data.get("merged_by") or data.get("merge_user") or {}
    return PullInfo(
        number=int(data["iid"]),
        url=str(data.get("web_url", "")),
        state="open" if state in ("opened", "locked") else "closed",
        merged=merged,
        merged_by=str(merged_by["username"]) if merged_by.get("username") else None,
        head_sha=head_sha,
        head_ref=str(data.get("source_branch", "")),
        head_repo=project_path if data.get("source_project_id") == data.get("target_project_id") else None,
        base_ref=str(data.get("target_branch", "")),
        draft=bool(data.get("draft") or data.get("work_in_progress")),
        merge_commit_sha=str(merge_sha) if merge_sha else None,
    )
