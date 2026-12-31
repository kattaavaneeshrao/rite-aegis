"""The deployed app that Pre QA and Post QA test, and the `app_request` tool that reaches it.

A repository's app profile is the `app_*` columns of `repositories`, set with `aegis-sdlc repo set-app`. A request
can only reach the profile's scheme and host, and only an allowed address of it (`app_address`: never loopback or
cloud metadata, private networks only when listed); redirects are returned, not followed; writes need the profile's
`app_write_allowed` (an operator's grant); the answer is capped and redacted before a model sees it.
"""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
import sqlalchemy as sa
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.ai.tools import ToolResult, ToolSpec
from aegis_sdlc.integrations.app_address import AppAddressRefused
from aegis_sdlc.models.tables import Repository, RepositoryApp
from aegis_sdlc.workspace.policy import redact

TIMEOUT_SECONDS = 10.0
BODY_LIMIT_BYTES = 65536

_READ_METHODS = frozenset({"GET", "HEAD"})
_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
# the caller may not set these: the identity comes from the profile, Host is the URL's own, and the framing
# headers belong to httpx
_DROPPED_HEADERS = frozenset(
    {"host", "authorization", "cookie", "connection", "content-length", "transfer-encoding"}
)
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# encoded forms of "..", "\" and "@": a server may decode them into a traversal or a host
_ENCODED_UNSAFE = re.compile(r"%2e|%5c|%40", re.IGNORECASE)
_BAD_APP_URL = "the app URL is not a valid http(s) URL"


@dataclass(frozen=True)
class AppProfile:
    """What the app tool may reach for one repository."""

    url: str
    version_url: str | None
    write_allowed: bool
    auth_env: str | None


@dataclass(frozen=True)
class AppResponse:
    """The app's answer. The body and the location are redacted; the body is cut at BODY_LIMIT_BYTES."""

    status: int
    content_type: str
    location: str | None
    body: str
    truncated: bool


class AppRequestRefused(Exception):
    """The request was not sent. The message is short and holds no secret, so it can go to a model."""


async def load_app_profile(
    session: AsyncSession, repository_id: uuid.UUID, environment: str | None = None
) -> AppProfile | None:
    """The app profile for a repository's environment, else its default profile, else None (no app URL)."""
    if environment is not None:
        row = await session.scalar(
            sa.select(RepositoryApp).where(
                RepositoryApp.repository_id == repository_id, RepositoryApp.environment == environment
            )
        )
        if row is not None:
            return AppProfile(
                url=row.app_url,
                version_url=row.app_version_url or None,
                write_allowed=row.app_write_allowed,
                auth_env=row.app_auth_env or None,
            )
    repository = await session.get(Repository, repository_id)
    if repository is None or not repository.app_url:
        return None
    return AppProfile(
        url=repository.app_url,
        version_url=repository.app_version_url or None,
        write_allowed=repository.app_write_allowed,
        auth_env=repository.app_auth_env or None,
    )


def _app_origin(profile: AppProfile) -> tuple[str, str, str]:
    """The scheme, the host (with its port, never a username or password) and the base path of the app URL."""
    try:
        parts = urlsplit(profile.url)
    except ValueError:
        raise AppRequestRefused(_BAD_APP_URL) from None
    netloc = parts.netloc.rsplit("@", 1)[-1]
    if parts.scheme not in ("http", "https") or not netloc:
        raise AppRequestRefused(_BAD_APP_URL)
    return parts.scheme, netloc, parts.path.rstrip("/")


def _target(profile: AppProfile, path: str) -> httpx.URL:
    """The URL of `path` on the app. Refused unless the path is a plain path below the app's base path."""
    if not path.startswith("/") or path.startswith("//"):
        raise AppRequestRefused("the path must start with / and must not start with //")
    if any(bad in path for bad in ("://", "\\", "..", "@")) or _CONTROL.search(path):
        raise AppRequestRefused("the path must not hold a scheme, a backslash, .., @ or a control character")
    if _ENCODED_UNSAFE.search(path):
        raise AppRequestRefused("the path must not hold an encoded .., backslash or @")
    scheme, netloc, base_path = _app_origin(profile)
    try:
        origin = httpx.URL(f"{scheme}://{netloc}/")
        url = httpx.URL(f"{scheme}://{netloc}{base_path}{path}")
    except httpx.InvalidURL:
        raise AppRequestRefused("the app URL or the path is not a valid URL") from None
    # the path cannot move the request to another host; the check is cheap and the rule matters
    if (url.scheme, url.host, url.port) != (origin.scheme, origin.host, origin.port):
        raise AppRequestRefused("the request would leave the app's host")
    return url


def _check_method(profile: AppProfile, method: str) -> str:
    verb = method.upper()
    if verb in _READ_METHODS or (profile.write_allowed and verb in _WRITE_METHODS):
        return verb
    if verb in _WRITE_METHODS:
        raise AppRequestRefused(f"{verb} is a write, and this app is read-only: GET and HEAD only")
    allowed = "GET, HEAD, POST, PUT, PATCH and DELETE" if profile.write_allowed else "GET and HEAD"
    raise AppRequestRefused(f"that method is not allowed: this app takes {allowed}")


def _caller_headers(headers: Mapping[str, str] | None) -> dict[str, str]:
    kept: dict[str, str] = {}
    for name, value in (headers or {}).items():
        lowered = name.lower()
        if lowered in _DROPPED_HEADERS or lowered.startswith("proxy-"):
            continue
        if not _HEADER_NAME.fullmatch(name) or _CONTROL.search(value):
            continue
        kept[name] = value
    return kept


def _app_authorization(profile: AppProfile) -> str | None:
    """The Authorization value named by the profile's environment variable, if the variable is set."""
    if profile.auth_env is None:
        return None
    value = os.environ.get(profile.auth_env, "")
    if not value:
        return None
    if _CONTROL.search(value):
        raise AppRequestRefused("the app's Authorization value is not a valid header value")
    return value


def _secrets(authorization: str | None) -> list[str]:
    """The values to hide wherever they appear: the whole header value and the credential after its scheme word."""
    if authorization is None:
        return []
    _, _, credential = authorization.partition(" ")
    return [value for value in (authorization, credential.strip()) if value]


async def _read_capped(response: httpx.Response) -> tuple[bytes, bool]:
    """The first BODY_LIMIT_BYTES of the body, and whether there was more."""
    raw = bytearray()
    async for chunk in response.aiter_bytes():
        raw.extend(chunk[: BODY_LIMIT_BYTES + 1 - len(raw)])
        if len(raw) > BODY_LIMIT_BYTES:
            break
    return bytes(raw[:BODY_LIMIT_BYTES]), len(raw) > BODY_LIMIT_BYTES


async def app_request(
    profile: AppProfile,
    http: httpx.AsyncClient,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: str | None = None,
) -> AppResponse:
    """Send one request to the app under test and return its answer.

    Raises AppRequestRefused, without a network call, when the request is not allowed, and when the app cannot be
    reached within TIMEOUT_SECONDS. `http` should be a client used only for this app: it keeps the app's cookies.
    """
    verb = _check_method(profile, method)
    url = _target(profile, path)
    sent = _caller_headers(headers)
    authorization = _app_authorization(profile)
    if authorization is not None:
        sent["Authorization"] = authorization
    secrets = _secrets(authorization)
    content = None if body is None else body.encode("utf-8", "replace")
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            async with http.stream(
                verb,
                url,
                headers=sent,
                content=content,
                timeout=TIMEOUT_SECONDS,
                follow_redirects=False,
            ) as response:
                raw, truncated = await _read_capped(response)
                status = response.status_code
                content_type = response.headers.get("content-type", "")
                location = response.headers.get("location")
    except AppAddressRefused as exc:
        raise AppRequestRefused(str(exc)) from None
    except (TimeoutError, httpx.HTTPError) as exc:
        # the class name only: the message may hold the URL, and the URL may hold a token
        raise AppRequestRefused(f"the app could not be reached: {type(exc).__name__}") from None
    return AppResponse(
        status=status,
        content_type=content_type,
        location=None if location is None else redact(location, secrets),
        body=redact(raw.decode("utf-8", errors="replace"), secrets),
        truncated=truncated,
    )


class AppRequestArgs(BaseModel):
    method: str = Field(
        min_length=1,
        max_length=16,
        description="GET or HEAD; POST, PUT, PATCH or DELETE only when the app allows writes",
    )
    path: str = Field(
        min_length=1,
        max_length=2048,
        description="a path on the app that starts with /, for example /health or /items?page=2",
    )
    headers: dict[str, str] | None = Field(
        default=None,
        description="extra request headers; Host, Authorization, Cookie and Proxy-* are ignored",
    )
    body: str | None = Field(
        default=None, max_length=BODY_LIMIT_BYTES, description="the request body, as text"
    )


def _as_text(response: AppResponse) -> str:
    lines = [f"status: {response.status}", f"content-type: {response.content_type or '(none)'}"]
    if response.location is not None:
        lines.append(f"location: {response.location}")
    lines.append(f"body (cut at {BODY_LIMIT_BYTES} bytes):" if response.truncated else "body:")
    lines.append(response.body or "(empty)")
    return "\n".join(lines)


def app_request_tool(profile: AppProfile, http: httpx.AsyncClient) -> ToolSpec:
    """The `app_request` tool of the agent loop: one request to the app under test, answered as text."""
    writes = (
        "Writes (POST, PUT, PATCH, DELETE) are allowed for this app."
        if profile.write_allowed
        else "This app is read-only: GET and HEAD only."
    )
    description = (
        "Send one HTTP request to the app under test; only its own host is reached. "
        f"{writes} Paths start with / and carry no scheme, host, .. or @. Redirects are not followed; the "
        "Location is shown. Host, Authorization, Cookie and Proxy-* headers are ignored. The app has "
        f"{TIMEOUT_SECONDS:g} s to answer and the body is cut at {BODY_LIMIT_BYTES // 1024} KB. Credentials in "
        "the answer are hidden."
    )

    async def request(args: AppRequestArgs) -> ToolResult:
        try:
            response = await app_request(
                profile, http, args.method, args.path, headers=args.headers, body=args.body
            )
        except AppRequestRefused as exc:
            return ToolResult(str(exc), error=True)
        return ToolResult(_as_text(response))

    return ToolSpec("app_request", description, AppRequestArgs, request)
