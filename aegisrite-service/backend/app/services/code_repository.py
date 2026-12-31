"""The code repository each application's code fixes go to: GitHub, GitLab, Bitbucket Cloud or
Azure DevOps. An Admin sets it per application in the console (provider, owner, name, address of
a self-managed GitLab); each environment of the application then has its own settings (on or
off, base branch, where the deployed app and its version answer, whether QA may write). Saving
registers the environment with the SDLC service; if the service cannot be reached the setting is
kept and registered later (retry). Where an application has no setting, the server's
SDLC_REPOSITORIES entry applies (GitHub). Every change is audited.

The names follow the SDLC Service's `RepositoryRef`: `owner` is the GitHub account, the GitLab
group (subgroups as `group/sub`), the Bitbucket workspace, or the Azure DevOps
`organization/project`; `name` is the repository.
"""

import ipaddress
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, cast, get_args
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.product import Environment, Product
from app.models.product_code_repository import EnvironmentCodeRepository, ProductCodeRepository
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.sdlc.client import SdlcClient, SdlcError

Provider = Literal["github", "gitlab", "bitbucket", "azure"]
PROVIDERS: tuple[str, ...] = get_args(Provider)

_GITHUB_OWNER = re.compile(r"^[A-Za-z0-9]+(-[A-Za-z0-9]+)*$")
_PART = re.compile(r"^[A-Za-z0-9._-]+$")
_BRANCH = re.compile(r"^[A-Za-z0-9._/-]+$")
_MESSAGE_CHARS = 500


class CodeRepositoryError(Exception):
    """A change that can't be made; `code` is the API's error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class CodeRepository:
    """The repository a code fix goes to, for one environment."""

    provider: Provider
    owner: str
    name: str
    base_branch: str = "main"
    host_url: str | None = None
    # "app": set in the console; "env": the server's SDLC_REPOSITORIES.
    source: Literal["app", "env"] = "app"

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.name}"


@dataclass(frozen=True)
class EnvironmentSettings:
    enabled: bool
    base_branch: str
    app_url: str | None
    version_url: str | None
    allow_writes: bool


@dataclass(frozen=True)
class RegisterResult:
    registered: bool
    message: str


def _invalid(message: str) -> CodeRepositoryError:
    return CodeRepositoryError("REPOSITORY_INVALID", message)


def validate_branch(value: str) -> str:
    branch = value.strip()
    if (
        not branch
        or len(branch) > 255
        or not _BRANCH.fullmatch(branch)
        or ".." in branch
        or "//" in branch
        or branch.startswith(("-", "/"))
        or branch.endswith(("/", ".", ".lock"))
        or any(part.startswith(".") for part in branch.split("/"))
    ):
        raise _invalid("The base branch is not a valid branch name")
    return branch


def _is_local_host(host: str) -> bool:
    """True for a host that would make the server call itself or its cloud metadata service:
    loopback, link-local (169.254.169.254 included), unspecified or multicast addresses, and
    `localhost` or `*.localhost`. Private ranges (10.x, 172.16-31.x, 192.168.x) are allowed on
    purpose: applications can legitimately live on an internal network."""
    name = host.lower().rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(name)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast


def _url(raw: str | None, *, what: str, schemes: tuple[str, ...], bare: bool) -> str | None:
    text = (raw or "").strip()
    if not text:
        return None
    example = "https://gitlab.example.com" if bare else "https://app.example.com/path"
    try:
        parts = urlsplit(text)
        port = parts.port
    except ValueError as exc:
        raise _invalid(f"{what} must look like {example}") from exc
    if (
        parts.scheme not in schemes
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.fragment
        or (bare and (parts.path not in ("", "/") or parts.query))
        or len(text) > 500
    ):
        raise _invalid(f"{what} must look like {example}")
    if _is_local_host(parts.hostname):
        raise _invalid(f"{what} can't be localhost or a link-local address")
    if bare:
        return f"https://{parts.hostname.lower()}{f':{port}' if port else ''}"
    return text


def validate(
    provider: str, owner: str, name: str, base_branch: str = "main", host_url: str | None = None
) -> CodeRepository:
    """The repository, trimmed and checked the way the SDLC Service will check it."""
    provider = provider.strip().lower()
    owner, name = owner.strip(), name.strip()
    if provider not in PROVIDERS:
        raise _invalid("The code host must be GitHub, GitLab, Bitbucket or Azure DevOps")
    segments = owner.split("/")
    if (
        not owner
        or len(owner) > 200
        or any(not _PART.fullmatch(s) or s in (".", "..") for s in segments)
    ):
        raise _invalid(
            "The owner may only have letters, digits, '.', '_' and '-', with '/' between parts"
        )
    if provider == "github" and (len(owner) > 39 or not _GITHUB_OWNER.fullmatch(owner)):
        raise _invalid("A GitHub owner is the account or organization name, such as rite-digital")
    if provider == "bitbucket" and len(segments) != 1:
        raise _invalid("A Bitbucket owner is the workspace name alone")
    if provider == "azure" and len(segments) != 2:
        raise _invalid("An Azure DevOps owner is organization/project")
    if not name or len(name) > 100 or not _PART.fullmatch(name) or name in (".", ".."):
        raise _invalid("The repository name may only have letters, digits, '.', '_' and '-'")
    if len(owner) + 1 + len(name) > 140:
        raise _invalid("The owner and repository name together may not pass 140 characters")
    address = None
    if (host_url or "").strip():
        if provider != "gitlab":
            raise _invalid("A host address is only for a self-managed GitLab")
        address = _url(host_url, what="The GitLab address", schemes=("https",), bare=True)
    return CodeRepository(
        provider=cast(Provider, provider),
        owner=owner,
        name=name,
        base_branch=validate_branch(base_branch),
        host_url=address,
    )


def validate_environment(
    *,
    enabled: bool,
    base_branch: str,
    app_url: str | None,
    version_url: str | None,
    allow_writes: bool,
) -> EnvironmentSettings:
    web = ("http", "https")
    return EnvironmentSettings(
        enabled=enabled,
        base_branch=validate_branch(base_branch),
        app_url=_url(app_url, what="The app address", schemes=web, bare=False),
        version_url=_url(version_url, what="The version address", schemes=web, bare=False),
        allow_writes=allow_writes,
    )


def _from_row(row: ProductCodeRepository, base_branch: str = "main") -> CodeRepository:
    return CodeRepository(
        provider=cast(Provider, row.provider),
        owner=row.owner,
        name=row.name,
        base_branch=base_branch,
        host_url=row.host_url,
        source="app",
    )


def from_env(product: str) -> CodeRepository | None:
    """The SDLC_REPOSITORIES entry for the product (a GitHub repository), if there is one."""
    for key, repository in settings.sdlc_repositories.items():
        if key.upper() == product.upper():
            return CodeRepository(
                provider="github",
                owner=repository.owner,
                name=repository.name,
                base_branch=repository.base_branch,
                source="env",
            )
    return None


async def get_product(session: AsyncSession, product: str) -> Product:
    found = await session.scalar(select(Product).where(Product.key == product))
    if found is None:
        raise CodeRepositoryError("PRODUCT_NOT_FOUND", f"Aegis has no application {product}")
    return found


async def get_environment(session: AsyncSession, product: str, environment: str) -> Environment:
    found = await session.scalar(
        select(Environment)
        .join(Product, Product.id == Environment.product_id)
        .where(Product.key == product, Environment.key == environment)
    )
    if found is None:
        raise CodeRepositoryError(
            "ENVIRONMENT_NOT_FOUND", f"Aegis has no environment {environment} for {product}"
        )
    return found


async def app_row(session: AsyncSession, product: str) -> ProductCodeRepository | None:
    found: ProductCodeRepository | None = await session.scalar(
        select(ProductCodeRepository)
        .join(Product, Product.id == ProductCodeRepository.product_id)
        .where(func.upper(Product.key) == product.upper())
    )
    return found


async def environment_rows(
    session: AsyncSession, product: str
) -> dict[str, EnvironmentCodeRepository]:
    """The environments' rows of an application, by environment key."""
    rows = await session.execute(
        select(Environment.key, EnvironmentCodeRepository)
        .join(EnvironmentCodeRepository, EnvironmentCodeRepository.environment_id == Environment.id)
        .join(Product, Product.id == Environment.product_id)
        .where(func.upper(Product.key) == product.upper())
    )
    return {key: row for key, row in rows.tuples()}  # noqa: C416


async def resolve(
    session: AsyncSession, product: str, environment: str | None = None
) -> CodeRepository | None:
    """The repository a code fix for the product's environment goes to: the console's setting
    (None if that environment has it turned off or not set up), else the server's."""
    row = await app_row(session, product)
    if row is None:
        return from_env(product)
    if environment is None:
        return _from_row(row)
    found = (await environment_rows(session, product)).get(environment)
    if found is None or not found.enabled:
        return None
    return _from_row(row, found.base_branch)


async def product_keys_for(session: AsyncSession, full_name: str) -> set[str]:
    """Keys of the applications whose repository (console setting) is `owner/name`."""
    rows = await session.execute(
        select(Product.key)
        .join(ProductCodeRepository, ProductCodeRepository.product_id == Product.id)
        .where(
            func.lower(ProductCodeRepository.owner + "/" + ProductCodeRepository.name)
            == full_name.lower()
        )
    )
    return {key.upper() for key in rows.scalars()}


def _identity(row: CodeRepository | None) -> dict[str, str | None] | None:
    if row is None:
        return None
    return {"provider": row.provider, "repository": row.full_name, "host_url": row.host_url}


async def _audit(
    session: AsyncSession,
    event: str,
    target: str,
    data: dict[str, Any],
    actor: str,
    reason: str,
) -> None:
    await AuditRepository(session).append_block(
        event,
        data,
        actor=AuditActor.user(actor),
        target_type="app_repository",
        target_id=target,
        reason=reason,
    )


async def set_repository(
    session: AsyncSession,
    product: str,
    repository: CodeRepository,
    *,
    actor: str,
    reason: str,
    now: datetime,
) -> CodeRepository | None:
    """Save the application's repository. Audited; the caller commits. Returns the repository it
    replaced, if there was one and it changed (so the old registrations can be removed)."""
    prod = await get_product(session, product)
    row = await app_row(session, product)
    before = _from_row(row) if row else None
    if before is not None and _identity(before) == _identity(repository):
        return None
    if row is None:
        session.add(
            ProductCodeRepository(
                product_id=prod.id,
                provider=repository.provider,
                owner=repository.owner,
                name=repository.name,
                host_url=repository.host_url,
                updated_by=actor,
                updated_at=now,
            )
        )
    else:
        row.provider, row.owner, row.name = repository.provider, repository.owner, repository.name
        row.host_url, row.updated_by, row.updated_at = repository.host_url, actor, now
        for env_row in (await environment_rows(session, product)).values():
            env_row.sdlc_registered_at, env_row.sdlc_message = None, None
    await _audit(
        session,
        "APP_REPOSITORY_CHANGED",
        product,
        {"product": product, "from": _identity(before), "to": _identity(repository)},
        actor,
        reason,
    )
    await session.flush()
    return before


async def set_environment(
    session: AsyncSession,
    product: str,
    environment: str,
    values: EnvironmentSettings,
    *,
    actor: str,
    reason: str,
    now: datetime,
) -> None:
    """Save one environment's settings (the application's repository must be set). Its
    registration is cleared: register it again afterwards. Audited; the caller commits."""
    if await app_row(session, product) is None:
        raise CodeRepositoryError(
            "REPOSITORY_NOT_SET", f"Set the code repository of {product} first"
        )
    env = await get_environment(session, product, environment)
    row = await session.scalar(
        select(EnvironmentCodeRepository).where(EnvironmentCodeRepository.environment_id == env.id)
    )
    after = {
        "enabled": values.enabled,
        "base_branch": values.base_branch,
        "app_url": values.app_url,
        "version_url": values.version_url,
        "allow_writes": values.allow_writes,
    }
    before = (
        None
        if row is None
        else {
            "enabled": row.enabled,
            "base_branch": row.base_branch,
            "app_url": row.app_url,
            "version_url": row.version_url,
            "allow_writes": row.allow_writes,
        }
    )
    if row is None:
        row = EnvironmentCodeRepository(environment_id=env.id)
        session.add(row)
    row.enabled, row.base_branch = values.enabled, values.base_branch
    row.app_url, row.version_url = values.app_url, values.version_url
    row.allow_writes = values.allow_writes
    row.sdlc_registered_at, row.sdlc_message = None, None
    row.updated_by, row.updated_at = actor, now
    if before != after:
        await _audit(
            session,
            "APP_REPOSITORY_ENV_CHANGED",
            f"{product}/{environment}",
            {"product": product, "environment": environment, "from": before, "to": after},
            actor,
            reason,
        )
    await session.flush()


async def remove_repository(
    session: AsyncSession, product: str, *, actor: str, reason: str
) -> tuple[CodeRepository, list[str]] | None:
    """Remove the console's setting and every environment's (SDLC_REPOSITORIES applies again, if
    it has an entry). Returns what was removed, for un-registering it. Audited; the caller
    commits."""
    await get_product(session, product)
    row = await app_row(session, product)
    if row is None:
        return None
    before = _from_row(row)
    rows = await environment_rows(session, product)
    for env_row in rows.values():
        await session.delete(env_row)
    await session.delete(row)
    await _audit(
        session,
        "APP_REPOSITORY_CHANGED",
        product,
        {"product": product, "from": _identity(before), "to": None},
        actor,
        reason,
    )
    await session.flush()
    return before, list(rows)


# --- Registering with the SDLC service ---


def _short(text: str) -> str:
    return " ".join(text.split())[:_MESSAGE_CHARS]


def _remote_ref(repository: CodeRepository) -> dict[str, Any]:
    return {"host": repository.provider, "owner": repository.owner, "name": repository.name}


async def _post(sdlc: SdlcClient, path: str, payload: dict[str, Any]) -> Any:
    """One call to the service; a 409 conflict (two saves at once) is tried once more."""
    try:
        return await sdlc.post(path, payload)
    except SdlcError as exc:
        if exc.status_code != 409:
            raise
        return await sdlc.post(path, payload)


async def _remove(sdlc: SdlcClient, repository: CodeRepository, environment: str) -> None:
    """`POST /v1/repositories/remove`; a repository the service does not know is already removed."""
    try:
        await _post(
            sdlc, "/v1/repositories/remove", _remote_ref(repository) | {"environment": environment}
        )
    except SdlcError as exc:
        if exc.status_code != 404:
            raise


async def unregister(
    sdlc: SdlcClient, repository: CodeRepository, environments: list[str]
) -> list[str]:
    """Tell the service to forget the environments (`POST /v1/repositories/remove`). Returns the
    environments it could not be told about."""
    failed: list[str] = []
    for environment in environments:
        try:
            await _remove(sdlc, repository, environment)
        except SdlcError:
            failed.append(environment)
    return failed


def _failed_checks(data: Any) -> str:
    """The register answer's checks (a dict keyed by name, each {ok, detail}) that did not pass,
    as a plain sentence; empty when all passed."""
    checks = data.get("checks") if isinstance(data, dict) else None
    if not isinstance(checks, dict):
        return ""
    bad = [
        f"{name.replace('_', ' ')}: {c.get('detail', 'failed')}"
        for name, c in checks.items()
        if isinstance(c, dict) and c.get("ok") is False
    ]
    return _short(" (check failed: " + "; ".join(bad) + ")") if bad else ""


async def register_environment(
    session: AsyncSession, sdlc: SdlcClient, product: str, environment: str, *, now: datetime
) -> RegisterResult:
    """Register the environment with the SDLC service (`POST /v1/repositories/register`, an
    upsert), or, if it is turned off, remove it there. The outcome is kept on the environment's
    row; the caller commits."""
    row = await app_row(session, product)
    env_row = (await environment_rows(session, product)).get(environment)
    if row is None or env_row is None:
        raise CodeRepositoryError(
            "REPOSITORY_NOT_SET", f"No code repository is set for {product} {environment}"
        )
    repository = _from_row(row, env_row.base_branch)
    try:
        if env_row.enabled:
            reply = await _post(
                sdlc,
                "/v1/repositories/register",
                _remote_ref(repository)
                | {
                    "host_url": repository.host_url,
                    "base_branch": repository.base_branch,
                    "environment": environment,
                    "app": {
                        "url": env_row.app_url,
                        "version_url": env_row.version_url,
                        "allow_writes": env_row.allow_writes,
                    },
                },
            )
            if isinstance(reply.data, dict) and reply.data.get("registered") is False:
                raise SdlcError(
                    status_code=422,
                    code="not_registered",
                    message="The SDLC service did not register the repository",
                    retryable=False,
                )
            message = "Registered with the SDLC service" + _failed_checks(reply.data)
        else:
            await _remove(sdlc, repository, environment)
            message = "Turned off; removed from the SDLC service"
    except SdlcError as exc:
        env_row.sdlc_registered_at = None
        env_row.sdlc_message = _short(exc.message)
        await session.flush()
        return RegisterResult(False, env_row.sdlc_message)
    env_row.sdlc_registered_at, env_row.sdlc_message = now, message
    await session.flush()
    return RegisterResult(True, message)


async def register_all(
    session: AsyncSession, sdlc: SdlcClient, product: str, *, now: datetime
) -> None:
    for environment in await environment_rows(session, product):
        await register_environment(session, sdlc, product, environment, now=now)


async def check_repository(
    sdlc: SdlcClient, repository: CodeRepository
) -> list[tuple[str, bool, str]]:
    """Ask the service to check the repository (`POST /v1/repositories/check`: the app is
    installed or the token works, the base branch exists and is protected)."""
    try:
        reply = await _post(
            sdlc,
            "/v1/repositories/check",
            _remote_ref(repository)
            | {"host_url": repository.host_url, "base_branch": repository.base_branch},
        )
    except SdlcError as exc:
        return [("SDLC service", False, _short(exc.message))]
    data = reply.data if isinstance(reply.data, dict) else {}
    checks = [
        (str(c.get("name", "Check")), bool(c.get("ok")), _short(str(c.get("detail", ""))))
        for c in data.get("checks", [])
        if isinstance(c, dict)
    ]
    if not checks:
        checks = [("Repository", bool(data.get("ok")), "The SDLC service checked it")]
    return checks
