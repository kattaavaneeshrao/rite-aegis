"""Clients and the repositories they may use."""

from __future__ import annotations

import uuid
from urllib.parse import urlsplit

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql as pg
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import Client, Repository, RepositoryApp

# Where each provider's repositories live when the repository has no host_url of its own.
_DEFAULT_SOURCE_HOSTS = {
    "github": "github.com",
    "gitlab": "gitlab.com",
    "bitbucket": "bitbucket.org",
    "azure": "dev.azure.com",
}


def source_host(provider: str, host_url: str | None) -> str:
    """The host an https source of this repository must be on: its own host_url's, else the provider's default."""
    if provider in ("gitlab", "azure") and host_url:  # self-managed GitLab / Azure DevOps on their own host
        hostname = urlsplit(host_url).hostname
        if hostname:
            return hostname
    return _DEFAULT_SOURCE_HOSTS.get(provider, "github.com")


async def get(session: AsyncSession, client_id: str) -> Client | None:
    """Return the client with this id, or None."""
    return await session.get(Client, client_id)


async def list_all(session: AsyncSession) -> list[Client]:
    """Return every client, by id."""
    return list((await session.scalars(sa.select(Client).order_by(Client.id))).all())


async def add(session: AsyncSession, *, client_id: str, name: str, webhook_url: str, jwks_url: str) -> Client:
    """Register a client. Raises IntegrityError if the id exists."""
    client = Client(id=client_id, name=name, webhook_url=webhook_url, jwks_url=jwks_url)
    session.add(client)
    await session.flush()
    return client


async def set_stopped(session: AsyncSession, client_id: str, *, stopped: bool, reason: str | None) -> bool:
    """Stop or resume a client's intake. Returns False if there is no such client."""
    client = await get(session, client_id)
    if client is None:
        return False
    client.stopped = stopped
    client.stop_reason = reason if stopped else None
    await session.flush()
    return True


async def find_allowed_repository(
    session: AsyncSession, *, client_id: str, host: str, owner: str, name: str
) -> Repository | None:
    """Return the allowed repository row for this client, or None. GitHub names ignore case."""
    return await session.scalar(
        sa.select(Repository).where(
            Repository.client_id == client_id,
            Repository.host == host,
            sa.func.lower(Repository.owner) == owner.lower(),
            sa.func.lower(Repository.name) == name.lower(),
            Repository.allowed.is_(True),
        )
    )


async def add_repository(
    session: AsyncSession,
    *,
    client_id: str,
    owner: str,
    name: str,
    default_base_branch: str,
    provider: str = "github",
    host_url: str | None = None,
) -> Repository:
    """Allow a repository for a client (GitHub, or GitLab with its host URL).

    Raises IntegrityError if the client is unknown or it exists.
    """
    repository = Repository(
        client_id=client_id,
        host="github",
        owner=owner,
        name=name,
        default_base_branch=default_base_branch,
        provider=provider,
        host_url=host_url,
    )
    session.add(repository)
    await session.flush()
    return repository


async def list_repositories(session: AsyncSession, client_id: str | None = None) -> list[Repository]:
    """Return repositories, optionally only one client's."""
    query = sa.select(Repository).order_by(Repository.client_id, Repository.owner, Repository.name)
    if client_id is not None:
        query = query.where(Repository.client_id == client_id)
    return list((await session.scalars(query)).all())


async def disallow_repository(session: AsyncSession, *, client_id: str, owner: str, name: str) -> bool:
    """Stop allowing a repository. Returns False if it is not registered."""
    result = await session.execute(
        sa.update(Repository)
        .where(Repository.client_id == client_id, Repository.owner == owner, Repository.name == name)
        .values(allowed=False)
    )
    assert isinstance(result, CursorResult)
    return result.rowcount > 0


async def set_repository_source(
    session: AsyncSession, *, client_id: str, owner: str, name: str, source: str
) -> bool:
    """Set where a repository's workspaces are filled from. Returns False if it is not registered.

    Raises:
        ValueError: An https source is not on the repository's own code host (a GitHub repository is filled from
            github.com only, a GitLab one from its GitLab host, and so on).
    """
    row = await session.scalar(
        sa.select(Repository).where(
            Repository.client_id == client_id, Repository.owner == owner, Repository.name == name
        )
    )
    if row is None:
        return False
    if source.startswith("https://"):
        expected = source_host(row.provider, row.host_url)
        if urlsplit(source).hostname != expected:
            raise ValueError(f"source must be on {expected} for this {row.provider} repository")
    result = await session.execute(
        sa.update(Repository)
        .where(Repository.client_id == client_id, Repository.owner == owner, Repository.name == name)
        .values(source=source)
    )
    assert isinstance(result, CursorResult)
    return result.rowcount > 0


async def set_repository_build_override(
    session: AsyncSession, *, client_id: str, owner: str, name: str, override: dict[str, JsonValue] | None
) -> bool:
    """Set (or with None, clear) how a repository is installed and tested. Returns False if it is not registered."""
    result = await session.execute(
        sa.update(Repository)
        .where(Repository.client_id == client_id, Repository.owner == owner, Repository.name == name)
        .values(build_override=sa.null() if override is None else override)
    )
    assert isinstance(result, CursorResult)
    return result.rowcount > 0


async def set_repository_preview(
    session: AsyncSession, *, client_id: str, owner: str, name: str, preview: dict[str, JsonValue] | None
) -> bool:
    """Set (or with None, clear) the pages the tester screenshots. Returns False if the repository is not registered."""
    result = await session.execute(
        sa.update(Repository)
        .where(Repository.client_id == client_id, Repository.owner == owner, Repository.name == name)
        .values(preview=sa.null() if preview is None else preview)
    )
    assert isinstance(result, CursorResult)
    return result.rowcount > 0


async def set_repository_app_profile(
    session: AsyncSession,
    *,
    client_id: str,
    owner: str,
    name: str,
    url: str,
    version_url: str | None,
    write_allowed: bool,
    auth_env: str | None,
) -> bool:
    """Replace a repository's app profile (all four fields). Returns False if it is not registered."""
    result = await session.execute(
        sa.update(Repository)
        .where(Repository.client_id == client_id, Repository.owner == owner, Repository.name == name)
        .values(
            app_url=url,
            app_version_url=version_url,
            app_write_allowed=write_allowed,
            app_auth_env=auth_env,
        )
    )
    assert isinstance(result, CursorResult)
    return result.rowcount > 0


async def find_repository(
    session: AsyncSession, *, client_id: str, owner: str, name: str
) -> Repository | None:
    """The client's repository with this owner and name, allowed or not (names ignore case), or None."""
    return await session.scalar(
        sa.select(Repository).where(
            Repository.client_id == client_id,
            sa.func.lower(Repository.owner) == owner.lower(),
            sa.func.lower(Repository.name) == name.lower(),
        )
    )


async def find_repository_of_another_client(
    session: AsyncSession, *, client_id: str, provider: str, host_url: str | None, owner: str, name: str
) -> Repository | None:
    """Another client's registered (allowed) repository with this provider, code host, owner and name, or None.

    Names ignore case; a missing `host_url` is the provider's own host and matches only another missing one.
    """
    return await session.scalar(
        sa.select(Repository)
        .where(
            Repository.client_id != client_id,
            Repository.allowed.is_(True),
            Repository.provider == provider,
            sa.func.coalesce(sa.func.lower(Repository.host_url), "") == (host_url or "").lower(),
            sa.func.lower(Repository.owner) == owner.lower(),
            sa.func.lower(Repository.name) == name.lower(),
        )
        .limit(1)
    )


async def find_repository_app(
    session: AsyncSession, *, repository_id: uuid.UUID, environment: str
) -> RepositoryApp | None:
    """The app profile of one environment of a repository, or None."""
    return await session.scalar(
        sa.select(RepositoryApp).where(
            RepositoryApp.repository_id == repository_id, RepositoryApp.environment == environment
        )
    )


async def upsert_repository_app(
    session: AsyncSession,
    *,
    repository_id: uuid.UUID,
    environment: str,
    url: str,
    version_url: str | None,
    write_allowed: bool,
    auth_env: str | None = None,
) -> None:
    """Create or replace the app profile of one environment of a repository."""
    values = {
        "app_url": url,
        "app_version_url": version_url,
        "app_write_allowed": write_allowed,
        "app_auth_env": auth_env,
    }
    statement = pg.insert(RepositoryApp).values(
        repository_id=repository_id, environment=environment, **values
    )
    await session.execute(
        statement.on_conflict_do_update(
            constraint="uq_repository_apps_environment", set_={**values, "updated_at": sa.func.now()}
        )
    )


async def delete_repository_app(session: AsyncSession, *, repository_id: uuid.UUID, environment: str) -> bool:
    """Drop the app profile of one environment. Returns False if it had none."""
    result = await session.execute(
        sa.delete(RepositoryApp).where(
            RepositoryApp.repository_id == repository_id, RepositoryApp.environment == environment
        )
    )
    assert isinstance(result, CursorResult)
    return result.rowcount > 0
