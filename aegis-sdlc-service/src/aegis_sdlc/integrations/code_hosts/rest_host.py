"""What the Bitbucket Cloud and Azure DevOps clients share: errors, the token rules and one HTTP call with the rate-limit rules.

The same rules as `git.gitlab_api`, written once for the two newer hosts:

- A token comes from the environment, per repository (`SDLC_<HOST>_TOKEN_<OWNER>_<NAME>`) or service-wide (a setting). It is
  only ever sent in the authorization header and, for the one git exec, to the sandbox as `CloneCredentials`. It is never put
  in a log line, an exception message, an event or a repr: error text is cut and has the token removed.
- 401 is refused as `token_invalid`; 404 raises a not-found error (or returns None for `missing_ok` reads); 429 waits out a
  short `Retry-After` and otherwise raises a rate-limited error; reads are retried on a network error or a 5xx.
- Errors subclass the GitHub error family on purpose: the poller, the tasks and the stages already handle that family.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from typing import Any

import httpx
from pydantic import SecretStr

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.code_hosts.github_api import GitHubError, GitHubNotFound, GitHubRateLimited
from aegis_sdlc.integrations.code_hosts.port import PublishRefused

logger = logging.getLogger(__name__)

PAGE_SIZE = 100
MAX_PAGES = 10
BODY_SNIPPET = 200
RETRIES = 2

_NON_ENV = "".join(chr(c) for c in range(128) if not chr(c).isalnum())
Params = Mapping[str, str | int] | list[tuple[str, str | int | float | bool | None]]


class RestHostError(GitHubError):
    """A call to a code host failed.

    Args:
        status: The HTTP status (0 when the host could not be reached).
        message: Safe to log: no token, header or request body in it.
    """

    label = "host"

    def __init__(self, status: int, message: str) -> None:
        Exception.__init__(self, f"{self.label} {status}: {message}")
        self.status = status
        self.message = message


class RestHostNotFound(RestHostError, GitHubNotFound):
    """404 (also what a host answers when the token may not see the repository)."""


class RestHostRateLimited(RestHostError, GitHubRateLimited):
    """429 that is not worth waiting out inside this call.

    Args:
        status: The HTTP status.
        retry_after: Seconds until the host allows the call again.
    """

    def __init__(self, status: int, retry_after: float) -> None:
        RestHostError.__init__(self, status, f"rate limited, retry after {retry_after:.0f}s")
        self.retry_after = retry_after


def env_name(prefix: str, owner: str, repo: str) -> str:
    """`<prefix>_<OWNER>_<NAME>`: upper case, every character that is not a letter or digit becomes `_`."""
    table = str.maketrans(dict.fromkeys(_NON_ENV, "_"))
    return f"{prefix}_{owner.translate(table).upper()}_{repo.translate(table).upper()}"


def any_token_in_environment(
    prefix: str, setting: SecretStr | None, environ: Mapping[str, str] | None
) -> bool:
    """True when a token is set service-wide or for any repository (`<prefix>_*`)."""
    if setting is not None:
        return True
    env = os.environ if environ is None else environ
    return any(key.startswith(f"{prefix}_") and env[key].strip() for key in env)


def with_labels(body: str, labels: tuple[str, ...]) -> str:
    """The description with the labels as a last line (Bitbucket pull requests have no labels)."""
    return f"{body}\n\nlabels: {', '.join(labels)}" if labels else body


def snippet(response: httpx.Response, *keys: str) -> str:
    """A short error text from the JSON body (first of `keys` that is set), else the status."""
    message = ""
    try:
        body = response.json()
        for key in keys:
            value = body.get(key)
            if isinstance(value, Mapping):
                value = value.get("message")
            if value:
                message = str(value)
                break
    except (ValueError, AttributeError):
        message = ""
    return message[:BODY_SNIPPET] or f"status {response.status_code}"


class RestHost(ABC):
    """The HTTP side of one code host client: token lookup, one call with retries, the rate-limit wait.

    Args:
        settings: Service settings (token, timeouts, rate-limit patience).
        base_url: The API root every relative path is joined to.
        transport: An httpx transport; tests pass a mock.
        sleep: Awaitable sleep; tests pass a recorder.
        environ: Where per-repository tokens are read from; tests pass a dict.
        clock: Seconds since the epoch, to turn a reset time into a wait.
    """

    provider = ""
    error_class: type[RestHostError] = RestHostError
    not_found_class: type[RestHostNotFound] = RestHostNotFound
    rate_limited_class: type[RestHostRateLimited] = RestHostRateLimited

    def __init__(
        self,
        settings: Settings,
        base_url: str,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Any] = asyncio.sleep,
        environ: Mapping[str, str] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.settings = settings
        self._base_url = base_url
        self.transport = transport
        self.sleep = sleep
        self.environ: Mapping[str, str] = os.environ if environ is None else environ
        self.clock = clock
        self._http: httpx.AsyncClient | None = None

    @property
    @abstractmethod
    def _timeout(self) -> float: ...

    @property
    @abstractmethod
    def _max_wait(self) -> int: ...

    @abstractmethod
    def _service_token(self) -> str | None:
        """The service-wide token, if the setting is set."""

    @abstractmethod
    def _token_env(self, owner: str, repo: str) -> str:
        """The environment variable of one repository's token."""

    @abstractmethod
    def _auth_headers(self, token: str) -> dict[str, str]:
        """The authorization header for this host."""

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                transport=self.transport,
                headers={"Accept": "application/json", "User-Agent": "aegis-sdlc"},
            )
        return self._http

    async def aclose(self) -> None:
        """Release the connection pool."""
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    def token_for(self, owner: str, repo: str) -> str:
        """The token for this repository: its own environment variable, else the service-wide one.

        Raises:
            PublishRefused: `token_not_configured` when neither is set.
        """
        specific = self.environ.get(self._token_env(owner, repo), "").strip()
        if specific:
            return specific
        service = self._service_token()
        if service:
            return service
        raise PublishRefused(
            "token_not_configured",
            f"set {self._token_env(owner, repo)} or SDLC_{self.provider.upper()}_TOKEN to a {self.provider} token",
        )

    @staticmethod
    def _redact(text: str, token: str) -> str:
        return text.replace(token, "[redacted]") if token else text

    def _error_text(self, response: httpx.Response) -> str:
        return snippet(response, "message", "error")

    def _is_unauthorized(self, response: httpx.Response) -> bool:
        return response.status_code == 401

    def _rate_limit_wait(self, response: httpx.Response) -> float:
        retry_after = response.headers.get("retry-after")
        if retry_after is not None:
            try:
                return max(float(retry_after), 1.0)
            except ValueError:
                return 60.0
        return 60.0

    def _own_url(self, url: str) -> bool:
        """Whether an absolute URL (a `next` link) is on this API: the token must not follow a link elsewhere."""
        return url.startswith(f"{self._base_url}/") or url == self._base_url

    async def _send(
        self,
        owner: str,
        repo: str,
        method: str,
        path: str,
        *,
        body: Mapping[str, object] | None = None,
        params: Params | None = None,
        expect: tuple[int, ...] = (200,),
        missing_ok: bool = False,
        raw_response: bool = False,
    ) -> Any:
        """One call with the rate-limit rules: wait out a short limit, otherwise raise the rate-limited error.

        Returns:
            The JSON body (None when empty or, for `missing_ok`, on 404); the `httpx.Response` with `raw_response`.

        Raises:
            PublishRefused: `token_not_configured`, or `token_invalid` on a 401.
        """
        token = self.token_for(owner, repo)
        attempts = 0
        while True:
            try:
                response = await self._client().request(
                    method, path, json=body, params=params, headers=self._auth_headers(token)
                )
            except httpx.HTTPError as exc:
                if method == "GET" and attempts < RETRIES:
                    attempts += 1
                    await self.sleep(float(attempts))
                    continue
                raise self.error_class(
                    0, f"{self.provider} is not reachable ({type(exc).__name__})"
                ) from None
            if response.status_code in expect:
                if raw_response:
                    return response
                return response.json() if response.content else None
            if self._is_unauthorized(response):
                raise PublishRefused("token_invalid", f"{self.provider} refused the access token (401)")
            if response.status_code == 429:
                wait = self._rate_limit_wait(response)
                if wait <= self._max_wait and attempts < RETRIES:
                    attempts += 1
                    logger.warning(
                        "%s rate limit, waiting", self.provider, extra={"context": {"seconds": wait}}
                    )
                    await self.sleep(wait)
                    continue
                raise self.rate_limited_class(429, wait)
            if response.status_code >= 500 and method == "GET" and attempts < RETRIES:
                attempts += 1
                await self.sleep(float(attempts))
                continue
            text = self._redact(self._error_text(response), token)
            if response.status_code == 404:
                if missing_ok:
                    return None
                raise self.not_found_class(404, text)
            raise self.error_class(response.status_code, text)
