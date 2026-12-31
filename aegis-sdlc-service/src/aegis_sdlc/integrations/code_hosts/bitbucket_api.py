"""Bitbucket Cloud REST 2.0 access (`https://api.bitbucket.org/2.0`), with a repository or workspace access token.

A repository is `{workspace}/{repo slug}`: owner is the workspace, name the repository slug.

Token rules: a repository, project or workspace access token with the scopes `repository`, `repository:write`,
`pullrequest` and `pullrequest:write`. It comes from the environment (`SDLC_BITBUCKET_TOKEN_<OWNER>_<NAME>`, else the
service-wide `SDLC_BITBUCKET_TOKEN`) and is sent only as `Authorization: Bearer`; the sandbox gets it for the one git exec
(`GIT_ASKPASS`, user `x-token-auth`). See `git.rest_host` for how it is kept out of logs and errors.

Differences from the other hosts, handled here:

- Bitbucket pull requests have no labels. The publisher's labels go into the description footer (`labels: a, b`).
- The pull request and the build statuses name commits by their short hash: they are resolved to the full hash, because the
  publisher compares the head with the pushed commit.
- CI is the set of build statuses of the commit (Bitbucket Pipelines and other tools post them); the newest of each key counts.
- Bitbucket has no webhooks here (the poller reads state), and no review state is read.
- Nothing here merges: there is no method for it, and the target branch must have a branch restriction on pushes (checked
  at every publish; `SDLC_BITBUCKET_REQUIRE_PROTECTED_BASE`).
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote

import httpx

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.github_api import CiEvidence, CommitStatus, PullInfo
from aegis_sdlc.integrations.code_hosts.gitlab_api import CloneCredentials, normalize_host_url
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.rest_host import (
    MAX_PAGES,
    PAGE_SIZE,
    RestHost,
    RestHostError,
    RestHostNotFound,
    RestHostRateLimited,
    any_token_in_environment,
    env_name,
    with_labels,
)

WEB_URL = "https://bitbucket.org"
API_URL = "https://api.bitbucket.org/2.0"
ENV_PREFIX = "SDLC_BITBUCKET_TOKEN"
GIT_USER = "x-token-auth"
_SEGMENT = re.compile(r"[A-Za-z0-9_.-]{1,255}")
_TITLE_CHARS = 255
_BODY_CHARS = 100_000
_DRAFT_PREFIX = "Draft: "
# restriction kinds that stop a token from pushing to or merging into a branch
_PUSH_KINDS = frozenset({"push", "restrict_merges"})
# build status state -> the state names `git.ci` reads
_STATUS_STATE = {
    "SUCCESSFUL": "success",
    "FAILED": "failure",
    "STOPPED": "error",
    "INPROGRESS": "pending",
}


class BitbucketError(RestHostError):
    """A Bitbucket call failed (status 0: it could not be reached). The message has no token in it."""

    label = "bitbucket"


class BitbucketNotFound(BitbucketError, RestHostNotFound):
    """404 (also what Bitbucket answers when the token may not see the repository)."""


class BitbucketRateLimited(BitbucketError, RestHostRateLimited):
    """429 that is not worth waiting out inside this call."""

    def __init__(self, status: int, retry_after: float) -> None:
        RestHostRateLimited.__init__(self, status, retry_after)


def token_env_name(owner: str, repo: str) -> str:
    """The environment variable that holds the token of one repository: `SDLC_BITBUCKET_TOKEN_<OWNER>_<NAME>`."""
    return env_name(ENV_PREFIX, owner, repo)


def bitbucket_configured(settings: Settings, environ: Mapping[str, str] | None = None) -> bool:
    """True when a Bitbucket token is set, service-wide or for any repository."""
    return any_token_in_environment(ENV_PREFIX, settings.bitbucket_token, environ)


def split_bitbucket(full_name: str) -> tuple[str, str]:
    """`workspace/repo` as (workspace, repo slug).

    Raises:
        PublishRefused: `bad_repository` unless it is exactly two plain path parts.
    """
    parts = full_name.split("/")
    if len(parts) != 2 or any(not _SEGMENT.fullmatch(p) or p in (".", "..") for p in parts):
        raise PublishRefused("bad_repository", "the repository must be workspace/repo")
    return parts[0], parts[1]


def normalize_bitbucket_host(value: str | None) -> str:
    """`https://bitbucket.org` (the only Bitbucket Cloud host) for an unset value.

    Raises:
        ValueError: It names another host.
    """
    if normalize_host_url(value, WEB_URL) != WEB_URL:
        raise ValueError("Bitbucket Cloud is https://bitbucket.org (Bitbucket Server is not supported)")
    return WEB_URL


def _quote_query(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


class BitbucketApi(RestHost):
    """The Bitbucket Cloud calls the adapter needs. One instance per task: it holds an HTTP client.

    Args:
        settings: Service settings (token, timeouts, rate-limit patience).
        transport: An httpx transport; tests pass a mock.
        sleep: Awaitable sleep; tests pass a recorder.
        environ: Where per-repository tokens are read from; tests pass a dict.
        clock: Seconds since the epoch.
    """

    provider = "bitbucket"
    supports_labels = False
    error_class = BitbucketError
    not_found_class = BitbucketNotFound
    rate_limited_class = BitbucketRateLimited

    def __init__(
        self,
        settings: Settings,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Any] | None = None,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        extra: dict[str, Any] = {}
        if sleep is not None:
            extra["sleep"] = sleep
        if clock is not None:
            extra["clock"] = clock
        super().__init__(settings, API_URL, transport, environ=environ, **extra)
        self.host_url = WEB_URL

    @property
    def _timeout(self) -> float:
        return self.settings.bitbucket_http_timeout_seconds

    @property
    def _max_wait(self) -> int:
        return self.settings.bitbucket_rate_limit_max_wait_seconds

    def _service_token(self) -> str | None:
        token = self.settings.bitbucket_token
        return token.get_secret_value() if token is not None else None

    def _token_env(self, owner: str, repo: str) -> str:
        return token_env_name(owner, repo)

    def _auth_headers(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    @staticmethod
    def _repo(owner: str, repo: str) -> str:
        return f"/repositories/{quote(owner, safe='')}/{quote(repo, safe='')}"

    # ---- repository and branches -----------------------------------------------------------------

    async def clone_credentials(self, owner: str, repo: str) -> CloneCredentials:
        """The URL, user and token the sandbox clones and pushes with, after checking the token sees the repository.

        Raises:
            PublishRefused: `token_not_configured`, `token_invalid`, or `project_not_accessible` (404).
        """
        token = self.token_for(owner, repo)
        try:
            await self._send(owner, repo, "GET", self._repo(owner, repo))
        except BitbucketNotFound:
            raise PublishRefused(
                "project_not_accessible",
                "the token cannot see the Bitbucket repository (or it does not exist)",
            ) from None
        return CloneCredentials(url=f"{WEB_URL}/{owner}/{repo}", username=GIT_USER, token=token)

    async def _paged(
        self, owner: str, repo: str, path: str, params: Mapping[str, str | int]
    ) -> tuple[list[Mapping[str, Any]], bool]:
        """Every `values` entry of a paged list (following `next` on this API only), and whether it was read to the end."""
        items: list[Mapping[str, Any]] = []
        url: str = path
        query: Mapping[str, str | int] | None = {**params, "pagelen": PAGE_SIZE}
        for _ in range(MAX_PAGES):
            data = await self._send(owner, repo, "GET", url, params=query)
            items += [entry for entry in data.get("values", []) if isinstance(entry, Mapping)]
            following = data.get("next")
            if not following:
                return items, True
            if not isinstance(following, str) or not self._own_url(following):
                return items, False
            # the `next` link already carries its query (page, pagelen)
            url, query = following, None
        return items, False

    async def branch_is_protected(self, owner: str, repo: str, branch: str) -> bool:
        """Whether a branch restriction on pushes or merges applies to the branch (glob or branching model).

        A token that is on a restriction's exempt list can still push; keep the token off those lists.
        """
        restrictions, _ = await self._paged(owner, repo, f"{self._repo(owner, repo)}/branch-restrictions", {})
        model: Mapping[str, Any] | None = None
        for restriction in restrictions:
            if restriction.get("kind") not in _PUSH_KINDS:
                continue
            match_kind = restriction.get("branch_match_kind")
            if match_kind == "glob":
                if fnmatch.fnmatchcase(branch, str(restriction.get("pattern", ""))):
                    return True
            elif match_kind == "branching_model":
                if model is None:
                    model = await self._send(
                        owner,
                        repo,
                        "GET",
                        f"{self._repo(owner, repo)}/effective-branching-model",
                        missing_ok=True,
                    )
                    model = model or {}
                if _branching_model_branch(model, restriction.get("branch_type")) == branch:
                    return True
        return False

    async def branch_head(self, owner: str, repo: str, branch: str) -> str | None:
        """The commit a branch points at, or None when the repository has no such branch."""
        data = await self._send(
            owner,
            repo,
            "GET",
            f"{self._repo(owner, repo)}/refs/branches/{quote(branch, safe='')}",
            missing_ok=True,
        )
        target = data.get("target") if isinstance(data, Mapping) else None
        sha = target.get("hash") if isinstance(target, Mapping) else None
        return str(sha) if sha else None

    # ---- pull requests ---------------------------------------------------------------------------

    async def _full_sha(self, owner: str, repo: str, sha: str) -> str:
        """The full hash of a commit named by a short one (Bitbucket's pull request payloads carry 12 characters)."""
        if len(sha) >= 40 or not sha:
            return sha
        data = await self._send(
            owner, repo, "GET", f"{self._repo(owner, repo)}/commit/{quote(sha, safe='')}", missing_ok=True
        )
        full = data.get("hash") if isinstance(data, Mapping) else None
        return str(full) if full else sha

    async def _info(self, owner: str, repo: str, data: Mapping[str, Any]) -> PullInfo:
        state = str(data.get("state", ""))
        merged = state == "MERGED"
        source = data.get("source") or {}
        destination = data.get("destination") or {}
        head = str((source.get("commit") or {}).get("hash") or "")
        merge_hash = (data.get("merge_commit") or {}).get("hash")
        closer = data.get("closed_by") or {}
        same_repo = (source.get("repository") or {}).get("full_name") == (
            destination.get("repository") or {}
        ).get("full_name")
        return PullInfo(
            number=int(data["id"]),
            url=str(((data.get("links") or {}).get("html") or {}).get("href", "")),
            state="open" if state == "OPEN" else "closed",
            merged=merged,
            merged_by=(str(closer.get("nickname") or closer.get("display_name") or "") or None)
            if merged
            else None,
            head_sha=await self._full_sha(owner, repo, head),
            head_ref=str((source.get("branch") or {}).get("name", "")),
            head_repo=f"{owner}/{repo}" if same_repo else None,
            base_ref=str((destination.get("branch") or {}).get("name", "")),
            draft=bool(data.get("draft")),
            merge_commit_sha=await self._full_sha(owner, repo, str(merge_hash)) if merge_hash else None,
        )

    async def find_pull(self, owner: str, repo: str, branch: str) -> PullInfo | None:
        """The newest pull request (any state) whose source branch is this branch of this repository."""
        data = await self._send(
            owner,
            repo,
            "GET",
            f"{self._repo(owner, repo)}/pullrequests",
            params=[
                ("q", f'source.branch.name="{_quote_query(branch)}"'),
                ("state", "OPEN"),
                ("state", "MERGED"),
                ("state", "DECLINED"),
                ("state", "SUPERSEDED"),
                ("sort", "-created_on"),
                ("pagelen", 5),
            ],
        )
        for item in data.get("values", []):
            if not isinstance(item, Mapping):
                continue
            info = await self._info(owner, repo, item)
            if info.head_repo is not None:
                return info
        return None

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo:
        """One pull request with its state, head, merge commit and who closed it."""
        data = await self._send(owner, repo, "GET", f"{self._repo(owner, repo)}/pullrequests/{number}")
        return await self._info(owner, repo, data)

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
        """Open a pull request from `head` into `base`; Bitbucket removes the source branch on merge when asked to.

        Labels are not supported by Bitbucket: they are written into the description.
        """
        payload: dict[str, object] = {
            "title": title[:_TITLE_CHARS],
            "description": with_labels(body, labels)[:_BODY_CHARS],
            "source": {"branch": {"name": head}},
            "destination": {"branch": {"name": base}},
            "close_source_branch": self.settings.bitbucket_close_source_branch,
        }
        if draft:
            payload["draft"] = True
        data = await self._send(
            owner, repo, "POST", f"{self._repo(owner, repo)}/pullrequests", body=payload, expect=(201,)
        )
        return await self._info(owner, repo, data)

    async def update_pull(self, owner: str, repo: str, number: int, *, title: str, body: str) -> PullInfo:
        """Change the title and description of an open pull request (a later round updated the text)."""
        data = await self._send(
            owner,
            repo,
            "PUT",
            f"{self._repo(owner, repo)}/pullrequests/{number}",
            body={"title": title[:_TITLE_CHARS], "description": body[:_BODY_CHARS]},
        )
        return await self._info(owner, repo, data)

    async def revert_pull(
        self, owner: str, repo: str, number: int, *, title: str, body: str, draft: bool
    ) -> PullInfo:
        """Bitbucket Cloud has no revert API, and the service makes no commits itself.

        Raises:
            PublishRefused: always, `revert_not_supported`.
        """
        raise PublishRefused(
            "revert_not_supported",
            "Bitbucket Cloud cannot revert a pull request through its API; revert the merge commit on Bitbucket",
        )

    async def add_labels(self, owner: str, repo: str, number: int, labels: tuple[str, ...]) -> None:
        """Bitbucket has no labels: nothing to do (the publisher writes them into the description)."""
        return None

    async def comment(self, owner: str, repo: str, number: int, text: str) -> None:
        """Add a comment to a pull request."""
        await self._send(
            owner,
            repo,
            "POST",
            f"{self._repo(owner, repo)}/pullrequests/{number}/comments",
            body={"content": {"raw": text[:_BODY_CHARS]}},
            expect=(201,),
        )

    # ---- CI --------------------------------------------------------------------------------------

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence:
        """The build statuses of a commit, in the form `git.ci.summarize` reads (the newest of each key)."""
        statuses, done = await self._paged(
            owner, repo, f"{self._repo(owner, repo)}/commit/{quote(sha, safe='')}/statuses", {}
        )
        newest: dict[str, Mapping[str, Any]] = {}
        for status in statuses:
            key = str(status.get("key") or status.get("name") or "")
            current = newest.get(key)
            if current is None or str(status.get("updated_on", "")) >= str(current.get("updated_on", "")):
                newest[key] = status
        found = [
            CommitStatus(
                str(s.get("name") or s.get("key") or ""),
                _STATUS_STATE.get(str(s.get("state", "")), "pending"),
            )
            for s in newest.values()
        ]
        if not done:
            found.append(CommitStatus("aegis: more CI results than were read", "pending"))
        return CiEvidence(statuses=tuple(found))


def _branching_model_branch(model: Mapping[str, Any], branch_type: object) -> str | None:
    """The branch the branching model names `development` or `production` (None when it names none)."""
    entry = model.get(str(branch_type)) or {}
    name = (entry.get("branch") or {}).get("name") if isinstance(entry, Mapping) else None
    return str(name) if name else None
