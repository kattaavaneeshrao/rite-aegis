"""Registering a repository for a client: what `aegis-sdlc repo add / set-source / set-app` do, shared with the API.

Both the CLI and `POST /v1/repositories/...` call these functions, so a repository is validated the same way wherever
it comes from. The validators raise `ValueError` with a short plain message; the API turns it into a 422.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.integrations.app_address import IPNetwork, check_app_url
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import host_url_for, split_full_name
from aegis_sdlc.models.tables import Repository
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.schemas.repositories import RegisterRepositoryRequest

ENV_VAR_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")

SOURCE_PATTERN = re.compile(
    r"fixture:[a-z0-9-]{1,64}|https://github[.]com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+"
    r"|https://[A-Za-z0-9.-]+(:[0-9]{1,5})?/[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)+"
)
SOURCE_HELP = (
    "source must be https://github.com/<owner>/<repo>, a GitLab, Bitbucket or Azure DevOps repository URL "
    "or fixture:<name>"
)


def http_url(value: str) -> str:
    """The URL when it is an http(s) URL with a host.

    Raises:
        ValueError: It is not.
    """
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"{value!r} is not an http(s) URL")
    return value


def app_url(value: str) -> str:
    """An app URL: http(s), and without a password (the deployment checker and the app tool read it).

    Raises:
        ValueError: It is not usable.
    """
    parts = urlsplit(http_url(value))
    if parts.username is not None or parts.password is not None:
        raise ValueError("the URL must not contain a username or password")
    return value


def optional_app_url(value: str | None) -> str | None:
    """`app_url` of a value that may be unset."""
    return None if value is None else app_url(value)


def source_url(value: str) -> str:
    """A repository source (where workspaces are filled from).

    Raises:
        ValueError: It is not a GitHub, GitLab, Bitbucket or Azure DevOps repository URL or `fixture:<name>`.
    """
    if not SOURCE_PATTERN.fullmatch(value):
        raise ValueError(SOURCE_HELP)
    return value


def stored_host_url(
    provider: str, owner: str, name: str, host_url: str | None, listed: Collection[str] = ()
) -> str | None:
    """The `host_url` to store for a repository, after the checks `repo add` makes.

    `listed` holds the self-managed code hosts an operator allowed (`Settings.code_hosts`).

    Raises:
        ValueError: The host URL does not suit the provider or is not allowed, or the owner and name do not have
            its shape.
    """
    if provider == "github":
        if host_url is not None:
            raise ValueError("host_url is only for gitlab, bitbucket or azure")
        return None
    try:
        split_full_name(provider, f"{owner}/{name}")
    except PublishRefused as exc:
        raise ValueError(f"{owner}/{name}: {exc.detail}") from exc
    try:
        return host_url_for(provider, host_url, listed)
    except ValueError as exc:
        raise ValueError(f"host_url: {exc}") from exc


def derived_source(provider: str, owner: str, name: str, host_url: str | None) -> str:
    """The https URL a repository's workspaces are filled from, by the rules of its provider."""
    if provider == "gitlab":
        return f"{host_url or 'https://gitlab.com'}/{owner}/{name}"
    if provider == "bitbucket":
        return f"https://bitbucket.org/{owner}/{name}"
    if provider == "azure":
        return f"{host_url or 'https://dev.azure.com'}/{owner}/_git/{name}"
    return f"https://github.com/{owner}/{name}"


@dataclass(frozen=True)
class Registered:
    """The repository row after registering, and whether an app profile is now saved for the environment."""

    repository: Repository
    app_saved: bool


class RegisterConflict(Exception):
    """Two registrations of the same repository raced; the caller may try again."""


class RepositoryOwnedByAnotherClient(Exception):
    """Another client has already registered this repository (provider, code host, owner and name)."""


async def owned_by_another_client(
    session: AsyncSession, *, client_id: str, provider: str, host_url: str | None, owner: str, name: str
) -> bool:
    """Whether another client has registered this repository, so this client may not register or probe it."""
    other = await clients_repo.find_repository_of_another_client(
        session, client_id=client_id, provider=provider, host_url=host_url, owner=owner, name=name
    )
    return other is not None


async def register(
    session: AsyncSession,
    *,
    client_id: str,
    request: RegisterRepositoryRequest,
    code_hosts: Collection[str] = (),
    app_networks: Sequence[IPNetwork] = (),
) -> Registered:
    """Create or update the client's repository and the app profile of one environment (an idempotent upsert).

    The caller commits. `code_hosts` and `app_networks` are the operator's lists (`Settings.code_hosts`,
    `Settings.app_network_list`).

    Writes to the app are an operator's grant (`aegis-sdlc repo set-app --allow-writes`), never a client's: a request
    with `app.allow_writes` true is refused, and a profile keeps its grant only while its scheme and host stay the same.

    Raises:
        ValueError: Something does not validate (the message says what).
        RepositoryOwnedByAnotherClient: Another client registered the repository first.
        RegisterConflict: The repository was created by someone else at the same moment.
    """
    host_url = stored_host_url(request.host, request.owner, request.name, request.host_url, code_hosts)
    source = source_url(derived_source(request.host, request.owner, request.name, host_url))
    app = request.app
    if app.allow_writes:
        raise ValueError(
            "app.allow_writes is an operator's choice: ask the SDLC operator (aegis-sdlc repo set-app --allow-writes)"
        )
    if app.url is None and app.version_url is not None:
        raise ValueError("app.url is needed when app.version_url is set")
    url = optional_app_url(app.url)
    version_url = optional_app_url(app.version_url)
    for checked in (url, version_url):
        if checked is not None:
            await check_app_url(checked, app_networks)
    # the same rule as `repo set-source`: an https source must be on the repository's own code host
    expected = clients_repo.source_host(request.host, host_url)
    if urlsplit(source).hostname != expected:
        raise ValueError(f"source must be on {expected} for this {request.host} repository")

    # registrations of one repository go one at a time, so two clients cannot both take it
    identity = f"repo:{request.host}:{host_url or ''}:{request.owner}/{request.name}".lower()
    await session.execute(sa.select(sa.func.pg_advisory_xact_lock(sa.func.hashtext(identity))))
    if await owned_by_another_client(
        session,
        client_id=client_id,
        provider=request.host,
        host_url=host_url,
        owner=request.owner,
        name=request.name,
    ):
        raise RepositoryOwnedByAnotherClient
    row = await clients_repo.find_repository(
        session, client_id=client_id, owner=request.owner, name=request.name
    )
    if row is None:
        try:
            async with session.begin_nested():
                row = await clients_repo.add_repository(
                    session,
                    client_id=client_id,
                    owner=request.owner,
                    name=request.name,
                    default_base_branch=request.base_branch,
                    provider=request.host,
                    host_url=host_url,
                )
        except IntegrityError as exc:
            raise RegisterConflict from exc
    else:
        row.default_base_branch = request.base_branch
        row.provider = request.host
        row.host_url = host_url
        row.allowed = True
    row.source = source

    if url is None:
        await clients_repo.delete_repository_app(
            session, repository_id=row.id, environment=request.environment
        )
        return Registered(row, app_saved=False)
    # an operator's write grant stays with the app it was given for (the same scheme and host), and its auth variable
    current = await clients_repo.find_repository_app(
        session, repository_id=row.id, environment=request.environment
    )
    same_app = current is not None and _origin(current.app_url) == _origin(url)
    await clients_repo.upsert_repository_app(
        session,
        repository_id=row.id,
        environment=request.environment,
        url=url,
        version_url=version_url,
        write_allowed=bool(same_app and current is not None and current.app_write_allowed),
        auth_env=current.app_auth_env if same_app and current is not None else None,
    )
    return Registered(row, app_saved=True)


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme.lower(), parts.netloc.rsplit("@", 1)[-1].lower()
