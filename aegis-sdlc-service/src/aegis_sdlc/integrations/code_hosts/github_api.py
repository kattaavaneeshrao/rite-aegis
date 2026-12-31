"""GitHub REST access as a GitHub App: app JWT, installation tokens scoped to one repository, and the calls we make.

Token rules (story 08b, the security invariants):

- The App private key is read from a mounted secret file and used only here, to sign a short-lived JWT (RS256, at most
  ten minutes). Neither the key nor the JWT is logged or stored.
- A repository's installation is looked up with the JWT and cached (the id is not a secret).
- An installation access token is asked for with `repositories: [<one repo>]` and the smallest permission set that
  works: contents write (push the branch), pull requests write (open it, label it, comment), checks read and commit
  statuses read (CI), metadata read. GitHub's answer is checked against that request: a token for more than one
  repository, or with any other permission, is refused. It lives at most one hour, is cached in memory only and is
  renewed five minutes before it ends. It is never written to disk, never put in a step log or event, and never handed
  to a workspace or an agent: only the sandboxd push and fetch execs get it, in the environment of that one command.
- Nothing here merges. There is no method for it, and branch protection on the base branch stops the token itself.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.port import PublishRefused

logger = logging.getLogger(__name__)

API_VERSION = "2022-11-28"
# the permissions of every installation token we ask for (nothing else is ever requested)
TOKEN_PERMISSIONS: dict[str, str] = {
    "contents": "write",
    "pull_requests": "write",
    "checks": "read",
    "statuses": "read",
    "metadata": "read",
}
_REVERT_MUTATION = (
    "mutation($id: ID!, $title: String, $body: String, $draft: Boolean) {"
    " revertPullRequest(input: {pullRequestId: $id, title: $title, body: $body, draft: $draft}) {"
    " revertPullRequest { number url state headRefName headRefOid baseRefName isDraft } } }"
)
_LEVEL = {"read": 1, "write": 2, "admin": 3}
# CI lists are read page by page (GitHub's maximum page size); 10 pages is far more than any real commit has
_CI_PAGE_SIZE = 100
_CI_MAX_PAGES = 10
_JWT_LIFETIME_S = 540
_RENEW_BEFORE_S = 300
_MAX_TOKEN_LIFETIME_S = 3600 + 120
_MAX_KEY_BYTES = 16 * 1024
_BODY_SNIPPET = 200
_RETRIES = 2


class GitHubError(Exception):
    """A GitHub call failed.

    Args:
        status: The HTTP status (0 when GitHub could not be reached).
        message: Safe to log: no token, header or request body in it.
    """

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"github {status}: {message}")
        self.status = status
        self.message = message


class GitHubNotFound(GitHubError):
    """404 (also what GitHub answers when the token may not see the repository)."""


class GitHubRateLimited(GitHubError):
    """A primary or secondary rate limit that is not worth waiting out inside this call.

    Args:
        retry_after: Seconds until GitHub allows the call again.
    """

    def __init__(self, status: int, retry_after: float) -> None:
        super().__init__(status, f"rate limited, retry after {retry_after:.0f}s")
        self.retry_after = retry_after


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class AppCredentials:
    """The App id and private key, plus the in-memory caches that live as long as the process.

    The caches hold no asyncio objects, so tasks that each run in their own event loop can share one instance.

    Args:
        app_id: The GitHub App's id.
        key_file: Path of the PEM private key (a mounted secret).
        clock: Seconds since the epoch; tests pass their own.
    """

    def __init__(self, app_id: int, key_file: Path, clock: Callable[[], float] = time.time) -> None:
        self._app_id = app_id
        self._key_file = key_file
        self._clock = clock
        self._key: rsa.RSAPrivateKey | None = None
        self._lock = threading.Lock()
        self._installations: dict[tuple[str, str], int] = {}
        self._tokens: dict[tuple[str, str], tuple[str, float]] = {}

    def _private_key(self) -> rsa.RSAPrivateKey:
        with self._lock:
            if self._key is None:
                data = self._key_file.read_bytes()
                if len(data) > _MAX_KEY_BYTES:
                    raise ValueError("the GitHub App private key file is too large")
                key = serialization.load_pem_private_key(data, password=None)
                if not isinstance(key, rsa.RSAPrivateKey):
                    raise ValueError("the GitHub App private key must be an RSA key")
                self._key = key
            return self._key

    def app_jwt(self) -> str:
        """A fresh JWT that authenticates as the App (RS256, valid at most ten minutes). Never log it."""
        now = int(self._clock())
        header = {"alg": "RS256", "typ": "JWT"}
        # issued a minute in the past: GitHub rejects a token from the future if the clocks differ a little
        claims = {"iat": now - 60, "exp": now + _JWT_LIFETIME_S, "iss": str(self._app_id)}
        signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}"
        signature = self._private_key().sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{signing_input}.{_b64(signature)}"

    def cached_installation(self, owner: str, repo: str) -> int | None:
        with self._lock:
            return self._installations.get((owner.lower(), repo.lower()))

    def remember_installation(self, owner: str, repo: str, installation_id: int) -> None:
        with self._lock:
            self._installations[(owner.lower(), repo.lower())] = installation_id

    def forget(self, owner: str, repo: str) -> None:
        """Drop what is cached for a repository (its installation was removed or its token was refused)."""
        with self._lock:
            self._installations.pop((owner.lower(), repo.lower()), None)
            self._tokens.pop((owner.lower(), repo.lower()), None)

    def cached_token(self, owner: str, repo: str) -> str | None:
        with self._lock:
            found = self._tokens.get((owner.lower(), repo.lower()))
        if found is None:
            return None
        token, expires_at = found
        return token if expires_at - self._clock() > _RENEW_BEFORE_S else None

    def remember_token(self, owner: str, repo: str, token: str, expires_at: float) -> None:
        with self._lock:
            self._tokens[(owner.lower(), repo.lower())] = (token, expires_at)

    @property
    def now(self) -> float:
        return self._clock()


_SHARED: dict[tuple[str, str], AppCredentials] = {}
_SHARED_LOCK = threading.Lock()


def credentials_from_settings(settings: Settings) -> AppCredentials:
    """The process-wide credentials for the configured App (one per App id and key file).

    Raises:
        ValueError: The GitHub App is not configured.
    """
    if settings.github_app_id is None or settings.github_app_private_key_file is None:
        raise ValueError("SDLC_GITHUB_APP_ID and SDLC_GITHUB_APP_PRIVATE_KEY_FILE must be set")
    key = (str(settings.github_app_id), str(settings.github_app_private_key_file))
    with _SHARED_LOCK:
        if key not in _SHARED:
            _SHARED[key] = AppCredentials(settings.github_app_id, settings.github_app_private_key_file)
        return _SHARED[key]


@dataclass(frozen=True)
class PullInfo:
    """A pull request as far as we read it."""

    number: int
    url: str
    state: str
    merged: bool
    merged_by: str | None
    head_sha: str
    head_ref: str
    head_repo: str | None
    base_ref: str
    draft: bool
    # the commit the merge made on the base branch (None until merged)
    merge_commit_sha: str | None = None


@dataclass(frozen=True)
class ReviewInfo:
    """A pull request review as the host reports it (never as a webhook payload says it)."""

    state: str
    body: str
    association: str
    user: str | None


@dataclass(frozen=True)
class CheckRun:
    name: str
    status: str
    conclusion: str | None


@dataclass(frozen=True)
class CheckSuite:
    app: str
    status: str
    conclusion: str | None


@dataclass(frozen=True)
class CommitStatus:
    context: str
    state: str


@dataclass(frozen=True)
class CiEvidence:
    """Everything CI said about one commit."""

    check_runs: tuple[CheckRun, ...] = ()
    suites: tuple[CheckSuite, ...] = ()
    statuses: tuple[CommitStatus, ...] = ()


@dataclass
class GitHubApi:
    """The GitHub REST calls the adapter needs. One instance per task: it holds an HTTP client of that event loop.

    Args:
        settings: Service settings (API root, timeouts, rate-limit patience).
        credentials: The App credentials and token caches (shared by the process).
        transport: An httpx transport; tests pass a mock.
        sleep: Awaitable sleep; tests pass a recorder.
    """

    settings: Settings
    credentials: AppCredentials
    transport: httpx.AsyncBaseTransport | None = None
    sleep: Callable[[float], Any] = asyncio.sleep
    _http: httpx.AsyncClient | None = field(default=None, init=False, repr=False)

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self.settings.github_api_url.rstrip("/"),
                timeout=self.settings.github_http_timeout_seconds,
                transport=self.transport,
                headers={
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": API_VERSION,
                    "User-Agent": "aegis-sdlc",
                },
            )
        return self._http

    async def aclose(self) -> None:
        """Release the connection pool."""
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    # ---- transport ----------------------------------------------------------------------------

    async def _send(
        self,
        method: str,
        path: str,
        *,
        bearer: str,
        body: Mapping[str, object] | None = None,
        params: Mapping[str, str | int] | None = None,
        expect: tuple[int, ...] = (200,),
    ) -> Any:
        """One call with the rate-limit rules: wait out a short limit, otherwise raise `GitHubRateLimited`."""
        attempts = 0
        while True:
            try:
                response = await self._client().request(
                    method,
                    path,
                    json=body,
                    params=params,
                    headers={"Authorization": f"Bearer {bearer}"},
                )
            except httpx.HTTPError as exc:
                if method == "GET" and attempts < _RETRIES:
                    attempts += 1
                    await self.sleep(float(attempts))
                    continue
                raise GitHubError(0, f"GitHub is not reachable ({type(exc).__name__})") from None
            if response.status_code in expect:
                return response.json() if response.content else None
            wait = _rate_limit_wait(response, self.credentials.now)
            if wait is not None:
                if wait <= self.settings.github_rate_limit_max_wait_seconds and attempts < _RETRIES:
                    attempts += 1
                    logger.warning("github rate limit, waiting", extra={"context": {"seconds": wait}})
                    await self.sleep(wait)
                    continue
                raise GitHubRateLimited(response.status_code, wait)
            if response.status_code >= 500 and method == "GET" and attempts < _RETRIES:
                attempts += 1
                await self.sleep(float(attempts))
                continue
            snippet = _snippet(response)
            if response.status_code == 404:
                raise GitHubNotFound(404, snippet)
            raise GitHubError(response.status_code, snippet)

    async def _app(self, method: str, path: str, **kwargs: Any) -> Any:
        return await self._send(method, path, bearer=self.credentials.app_jwt(), **kwargs)

    async def _as_installation(self, owner: str, repo: str, method: str, path: str, **kwargs: Any) -> Any:
        token = await self.installation_token(owner, repo)
        try:
            return await self._send(method, path, bearer=token, **kwargs)
        except GitHubError as exc:
            if exc.status == 401:
                # a token revoked early: forget it, so the next call asks for a new one
                self.credentials.forget(owner, repo)
            raise

    # ---- app and installation ------------------------------------------------------------------

    async def installation_id(self, owner: str, repo: str) -> int:
        """The id of the App's installation on this repository (looked up with the app JWT, then cached).

        Raises:
            PublishRefused: `app_not_installed` when the App is not installed on the repository.
        """
        cached = self.credentials.cached_installation(owner, repo)
        if cached is not None:
            return cached
        try:
            data = await self._app("GET", f"/repos/{quote(owner)}/{quote(repo)}/installation")
        except GitHubNotFound:
            raise PublishRefused(
                "app_not_installed", "the GitHub App is not installed on the repository"
            ) from None
        installation = int(data["id"])
        self.credentials.remember_installation(owner, repo, installation)
        return installation

    async def installation_token(self, owner: str, repo: str) -> str:
        """A token for this one repository, at most one hour old, from the cache or newly created.

        The caller must keep it out of logs, events, step logs, workspaces and agents.

        Raises:
            PublishRefused: The App is not installed, or GitHub issued a token wider than asked for.
        """
        cached = self.credentials.cached_token(owner, repo)
        if cached is not None:
            return cached
        installation = await self.installation_id(owner, repo)
        try:
            data = await self._app(
                "POST",
                f"/app/installations/{installation}/access_tokens",
                body={"repositories": [repo], "permissions": TOKEN_PERMISSIONS},
                expect=(201,),
            )
        except GitHubNotFound:
            self.credentials.forget(owner, repo)
            raise PublishRefused("app_not_installed", "the installation no longer exists") from None
        token, expires_at = _checked_token(data, repo, self.credentials.now)
        self.credentials.remember_token(owner, repo, token, expires_at)
        return token

    # ---- repository and branches ---------------------------------------------------------------

    async def branch_is_protected(self, owner: str, repo: str, branch: str) -> bool:
        """Whether GitHub reports the branch as protected (branch protection or a ruleset). Needs only metadata read."""
        data = await self._as_installation(
            owner, repo, "GET", f"/repos/{quote(owner)}/{quote(repo)}/branches/{quote(branch, safe='')}"
        )
        return bool(data.get("protected"))

    async def branch_head(self, owner: str, repo: str, branch: str) -> str | None:
        """The commit a branch points at, or None when the repository has no such branch."""
        try:
            data = await self._as_installation(
                owner, repo, "GET", f"/repos/{quote(owner)}/{quote(repo)}/branches/{quote(branch, safe='')}"
            )
        except GitHubNotFound:
            return None
        commit = data.get("commit")
        sha = commit.get("sha") if isinstance(commit, dict) else None
        return str(sha) if sha else None

    # ---- pull requests -------------------------------------------------------------------------

    async def find_pull(self, owner: str, repo: str, branch: str) -> PullInfo | None:
        """The newest pull request (any state) whose head is this branch of this repository."""
        data = await self._as_installation(
            owner,
            repo,
            "GET",
            f"/repos/{quote(owner)}/{quote(repo)}/pulls",
            params={
                "head": f"{owner}:{branch}",
                "state": "all",
                "sort": "created",
                "direction": "desc",
                "per_page": 5,
            },
        )
        pulls = [_pull(item) for item in data]
        return pulls[0] if pulls else None

    async def get_pull(self, owner: str, repo: str, number: int) -> PullInfo:
        """One pull request, with its merged state."""
        data = await self._as_installation(
            owner, repo, "GET", f"/repos/{quote(owner)}/{quote(repo)}/pulls/{number}"
        )
        return _pull(data)

    async def get_review(self, owner: str, repo: str, number: int, review_id: int) -> ReviewInfo:
        """One review of a pull request: its state, text and the reviewer's association with the repository."""
        data = await self._as_installation(
            owner, repo, "GET", f"/repos/{quote(owner)}/{quote(repo)}/pulls/{number}/reviews/{review_id}"
        )
        user = (data.get("user") or {}).get("login")
        return ReviewInfo(
            state=str(data.get("state") or "").lower(),
            body=str(data.get("body") or ""),
            association=str(data.get("author_association") or ""),
            user=user if isinstance(user, str) else None,
        )

    async def create_pull(
        self, owner: str, repo: str, *, title: str, body: str, head: str, base: str, draft: bool
    ) -> PullInfo:
        """Open a pull request from `head` (a branch of the same repository) into `base`."""
        data = await self._as_installation(
            owner,
            repo,
            "POST",
            f"/repos/{quote(owner)}/{quote(repo)}/pulls",
            body={"title": title[:250], "body": body[:60_000], "head": head, "base": base, "draft": draft},
            expect=(201,),
        )
        return _pull(data)

    async def update_pull(self, owner: str, repo: str, number: int, *, title: str, body: str) -> PullInfo:
        """Change the title and body of an open pull request (a later round updated the text)."""
        data = await self._as_installation(
            owner,
            repo,
            "PATCH",
            f"/repos/{quote(owner)}/{quote(repo)}/pulls/{number}",
            body={"title": title[:250], "body": body[:60_000]},
        )
        return _pull(data)

    async def revert_pull(
        self, owner: str, repo: str, number: int, *, title: str, body: str, draft: bool
    ) -> PullInfo:
        """Open a pull request that reverts a merged pull request (GitHub's `revertPullRequest`, over GraphQL).

        GitHub creates the revert branch and the pull request itself; nothing is merged.

        Raises:
            PublishRefused: `revert_not_supported` when GitHub cannot revert this pull request (not merged, or the
                merge conflicts with later changes).
            GitHubError: GitHub failed.
        """
        data = await self._as_installation(
            owner, repo, "GET", f"/repos/{quote(owner)}/{quote(repo)}/pulls/{number}"
        )
        node_id = data.get("node_id")
        if not isinstance(node_id, str) or not node_id:
            raise GitHubError(200, "GitHub sent no node id for the pull request")
        answer = await self._as_installation(
            owner,
            repo,
            "POST",
            self._graphql_url(),
            body={
                "query": _REVERT_MUTATION,
                "variables": {"id": node_id, "title": title[:250], "body": body[:60_000], "draft": draft},
            },
        )
        revert = _revert_node(answer)
        if revert is None:
            raise PublishRefused(
                "revert_not_supported",
                f"GitHub could not revert the pull request: {_graphql_error(answer)}",
            )
        return PullInfo(
            number=int(revert["number"]),
            url=str(revert.get("url", "")),
            state="open" if str(revert.get("state", "OPEN")) == "OPEN" else "closed",
            merged=False,
            merged_by=None,
            head_sha=str(revert.get("headRefOid", "")),
            head_ref=str(revert.get("headRefName", "")),
            head_repo=f"{owner}/{repo}",
            base_ref=str(revert.get("baseRefName", "")),
            draft=bool(revert.get("isDraft")),
        )

    def _graphql_url(self) -> str:
        root = self.settings.github_api_url.rstrip("/")
        # GitHub Enterprise Server serves REST at /api/v3 and GraphQL at /api/graphql
        return (root.removesuffix("/v3") + "/graphql") if root.endswith("/api/v3") else f"{root}/graphql"

    async def add_labels(self, owner: str, repo: str, number: int, labels: tuple[str, ...]) -> None:
        """Put labels on a pull request."""
        if labels:
            await self._as_installation(
                owner,
                repo,
                "POST",
                f"/repos/{quote(owner)}/{quote(repo)}/issues/{number}/labels",
                body={"labels": list(labels)},
            )

    async def comment(self, owner: str, repo: str, number: int, text: str) -> None:
        """Add a comment to a pull request."""
        await self._as_installation(
            owner,
            repo,
            "POST",
            f"/repos/{quote(owner)}/{quote(repo)}/issues/{number}/comments",
            body={"body": text[:60_000]},
            expect=(201,),
        )

    # ---- CI ------------------------------------------------------------------------------------

    async def _all_pages(
        self, owner: str, repo: str, path: str, key: str, params: Mapping[str, Any]
    ) -> tuple[list[Mapping[str, Any]], bool]:
        """Every item of a paged list (`key` in each page), and whether the list was read to its end.

        A failure on page 2 must not let CI read green, so all pages are read, up to `_CI_MAX_PAGES`.
        """
        items: list[Mapping[str, Any]] = []
        for page in range(1, _CI_MAX_PAGES + 1):
            data = await self._as_installation(
                owner, repo, "GET", path, params={**params, "per_page": _CI_PAGE_SIZE, "page": page}
            )
            batch = [entry for entry in data.get(key, []) if isinstance(entry, Mapping)]
            items += batch
            total = data.get("total_count")
            if len(batch) < _CI_PAGE_SIZE or (isinstance(total, int) and len(items) >= total):
                return items, True
        return items, False

    async def ci_evidence(self, owner: str, repo: str, sha: str) -> CiEvidence:
        """Check runs, check suites and commit statuses of a commit (every page of each)."""
        base = f"/repos/{quote(owner)}/{quote(repo)}/commits/{quote(sha, safe='')}"
        runs, runs_done = await self._all_pages(
            owner, repo, f"{base}/check-runs", "check_runs", {"filter": "latest"}
        )
        suites, suites_done = await self._all_pages(owner, repo, f"{base}/check-suites", "check_suites", {})
        statuses, statuses_done = await self._all_pages(owner, repo, f"{base}/status", "statuses", {})
        check_runs = [
            CheckRun(str(r.get("name", "")), str(r.get("status", "")), r.get("conclusion")) for r in runs
        ]
        if not (runs_done and suites_done and statuses_done):
            # more than the pages read: what was not read could be a failure, so CI stays "running", never green
            logger.warning(
                "ci evidence for %s/%s@%s has more than %d pages", owner, repo, sha[:12], _CI_MAX_PAGES
            )
            check_runs.append(CheckRun("aegis: more CI results than were read", "in_progress", None))
        return CiEvidence(
            check_runs=tuple(check_runs),
            suites=tuple(
                CheckSuite(
                    str((s.get("app") or {}).get("slug", "")), str(s.get("status", "")), s.get("conclusion")
                )
                for s in suites
            ),
            statuses=tuple(
                CommitStatus(str(s.get("context", "")), str(s.get("state", ""))) for s in statuses
            ),
        )


def _revert_node(answer: Any) -> Mapping[str, Any] | None:
    if not isinstance(answer, Mapping) or answer.get("errors"):
        return None
    mutation = (answer.get("data") or {}).get("revertPullRequest") or {}
    node = mutation.get("revertPullRequest")
    return node if isinstance(node, Mapping) else None


def _graphql_error(answer: Any) -> str:
    errors = answer.get("errors") if isinstance(answer, Mapping) else None
    first = errors[0] if isinstance(errors, list) and errors else {}
    message = first.get("message") if isinstance(first, Mapping) else None
    return str(message or "no revert pull request in the answer")[:_BODY_SNIPPET]


def _checked_token(data: Mapping[str, Any], repo: str, now: float) -> tuple[str, float]:
    """Accept GitHub's answer only if it is the narrow token we asked for."""
    token = data.get("token")
    if not isinstance(token, str) or not token:
        raise GitHubError(200, "no token in the installation token response")
    repositories = data.get("repositories")
    # the request names one repository, so GitHub answers with that list (for "selected" and "all repositories"
    # installations alike); an answer without it cannot be shown to be narrow, so it is refused, not trusted
    if not isinstance(repositories, list) or [
        str(r.get("name")) if isinstance(r, Mapping) else None for r in repositories
    ] != [repo]:
        raise PublishRefused("token_too_wide", "GitHub did not issue a token for exactly the one repository")
    granted = data.get("permissions")
    if not isinstance(granted, Mapping) or not granted:
        raise PublishRefused(
            "token_too_wide", "GitHub's token answer names no permissions, so they cannot be checked"
        )
    for name, level in granted.items():
        wanted = TOKEN_PERMISSIONS.get(name)
        if wanted is None or _LEVEL.get(str(level), 9) > _LEVEL[wanted]:
            raise PublishRefused(
                "token_too_wide", f"GitHub issued a token with the permission {name}:{level}"
            )
    expires_at = _parse_time(str(data.get("expires_at", "")))
    if expires_at is None or expires_at - now > _MAX_TOKEN_LIFETIME_S:
        raise PublishRefused("token_too_wide", "the installation token lives longer than one hour")
    return token, expires_at


def _parse_time(value: str) -> float | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).timestamp()
    except ValueError:
        return None


def _snippet(response: httpx.Response) -> str:
    try:
        message = str(response.json().get("message", ""))
    except (ValueError, AttributeError):
        message = ""
    return message[:_BODY_SNIPPET] or f"status {response.status_code}"


def _rate_limit_wait(response: httpx.Response, now: float) -> float | None:
    """Seconds to wait if the response is a rate limit (429, or 403 saying so), else None."""
    if response.status_code not in (403, 429):
        return None
    headers = response.headers
    retry_after = headers.get("retry-after")
    if retry_after is not None:
        try:
            return max(float(retry_after), 1.0)
        except ValueError:
            return 60.0
    if headers.get("x-ratelimit-remaining") == "0":
        reset = headers.get("x-ratelimit-reset")
        if reset is not None and reset.isdigit():
            return max(float(reset) - now, 1.0)
        return 60.0
    text = _snippet(response).lower()
    if response.status_code == 429 or "rate limit" in text or "abuse" in text:
        # a secondary limit without a Retry-After: GitHub asks for at least a minute
        return 60.0
    return None


def _pull(data: Mapping[str, Any]) -> PullInfo:
    head = data.get("head") or {}
    merged_by = data.get("merged_by") or {}
    head_repo = (head.get("repo") or {}).get("full_name")
    return PullInfo(
        number=int(data["number"]),
        url=str(data.get("html_url", "")),
        state=str(data.get("state", "")),
        merged=bool(data.get("merged") or data.get("merged_at")),
        merged_by=str(merged_by["login"]) if merged_by.get("login") else None,
        head_sha=str(head.get("sha", "")),
        head_ref=str(head.get("ref", "")),
        head_repo=str(head_repo) if head_repo else None,
        base_ref=str((data.get("base") or {}).get("ref", "")),
        draft=bool(data.get("draft")),
        merge_commit_sha=str(data["merge_commit_sha"]) if data.get("merge_commit_sha") else None,
    )
