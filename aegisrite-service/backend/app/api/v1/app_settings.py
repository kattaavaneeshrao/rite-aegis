"""Per-application settings and the "Add an app" checklist, for an Admin (Settings area)."""

from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.api.v1.code_fix import get_sdlc_client
from app.api.v1.maps import Box, Tester
from app.core.errors import HTTP_422, AppError
from app.models.product import Environment, Product
from app.repositories.product_repo import ProductRepository
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse, Reason
from app.sdlc.client import SdlcClient
from app.services import app_readiness, app_settings, code_repository

router = APIRouter(
    prefix="/settings/apps", tags=["app settings"], dependencies=[Depends(get_current_user)]
)

Session = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[CurrentUser, Depends(require_any_role("Admin"))]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]
KEY = r"^[A-Z][A-Z0-9_]{0,31}$"
ProductKey = Annotated[str, Path(pattern=KEY)]
EnvironmentKey = Annotated[str, Path(pattern=KEY)]
Sdlc = Annotated[SdlcClient, Depends(get_sdlc_client)]

NOT_FOUND = ("PRODUCT_NOT_FOUND", "ENVIRONMENT_NOT_FOUND", "SETTING_NOT_FOUND")


class SettingRead(BaseModel):
    key: str
    label: str
    unit: str
    help: str
    low: int
    high: int
    # The server's .env value, used where nothing is overridden.
    default: int
    # Every environment of the product, unless one has its own below.
    product_value: int | None
    environment_values: dict[str, int]


class AppSettingsRead(BaseModel):
    product: str
    environments: list[str]
    settings: list[SettingRead]


class SettingIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # None removes the override.
    value: int | None
    # None: every environment of the product.
    environment: str | None = Field(default=None, pattern=KEY)
    reason: Reason


class StepRead(BaseModel):
    key: str
    label: str
    status: Literal["done", "missing", "failing"]
    detail: str
    fix: str
    testable: bool


class ReadinessRead(BaseModel):
    product: str
    environment: str
    ready: bool
    steps: list[StepRead]


class CheckRead(BaseModel):
    name: str
    ok: bool
    detail: str
    latency_ms: int


def _error(exc: app_settings.AppSettingError) -> AppError:
    return AppError(
        status_code=status.HTTP_404_NOT_FOUND if exc.code in NOT_FOUND else HTTP_422,
        code=exc.code,
        message=str(exc),
    )


async def _read(session: AsyncSession, product: str) -> AppSettingsRead:
    try:
        rows = await app_settings.read_for_product(session, product)
    except app_settings.AppSettingError as exc:
        raise _error(exc) from exc
    products = await ProductRepository(session).list_with_environments()
    environments = next(([e.key for e in p.environments] for p in products if p.key == product), [])
    return AppSettingsRead(
        product=product,
        environments=environments,
        settings=[SettingRead(**row.__dict__) for row in rows],
    )


@router.get("/{product}", response_model=APIResponse[AppSettingsRead])
async def read_settings(
    product: ProductKey, session: Session, _admin: Admin
) -> APIResponse[AppSettingsRead]:
    """The product's settings: the server's value, and any override for the product or one of its
    environments."""
    return APIResponse(success=True, data=await _read(session, product))


# The application's code repository and each environment's use of it. Before the generic
# /{product}/{key} route below, which would otherwise take PUT .../repository as a setting
# called "repository".


class RepositoryFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(max_length=16)
    owner: str = Field(max_length=200)
    name: str = Field(max_length=100)
    # A self-managed GitLab's address; leave out for every other host.
    host_url: str | None = Field(default=None, max_length=255)


class RepositoryIn(RepositoryFields):
    reason: Reason


class RepositoryRemove(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason


class EnvironmentFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = True
    base_branch: str = Field(max_length=255)
    # Where the deployed app answers, and its version: the SDLC service tests a change against
    # them and checks a deploy has landed.
    app_url: str | None = Field(default=None, max_length=500)
    version_url: str | None = Field(default=None, max_length=500)
    allow_writes: bool = False


class EnvironmentIn(EnvironmentFields):
    reason: Reason


class RepositoryTestIn(BaseModel):
    """Test the saved repository, or these values before they are saved; `environment` picks the
    base branch to check."""

    model_config = ConfigDict(extra="forbid")

    repository: RepositoryFields | None = None
    environment: str | None = Field(default=None, pattern=KEY)
    base_branch: str | None = Field(default=None, max_length=255)


class RepositoryEnvironmentRead(BaseModel):
    environment: str
    # False: nothing is set for this environment yet.
    configured: bool
    enabled: bool
    base_branch: str | None
    app_url: str | None
    version_url: str | None
    allow_writes: bool
    # Whether the SDLC service has the environment, and in plain words why not.
    registered: bool
    registered_at: datetime | None
    sdlc_message: str | None
    updated_by: str | None
    updated_at: datetime | None


class RepositoryRead(BaseModel):
    product: str
    # False: no repository is set, so code fixes for this application are refused.
    configured: bool
    # "app": set here; "env": the server's SDLC_REPOSITORIES (a GitHub repository, one branch
    # for every environment), which a setting made here replaces; None when nothing is set.
    source: Literal["app", "env"] | None
    provider: str | None
    owner: str | None
    name: str | None
    host_url: str | None
    updated_by: str | None
    updated_at: datetime | None
    environments: list[RepositoryEnvironmentRead]


def _repository_error(exc: code_repository.CodeRepositoryError) -> AppError:
    return AppError(
        status_code=status.HTTP_404_NOT_FOUND
        if exc.code in ("PRODUCT_NOT_FOUND", "ENVIRONMENT_NOT_FOUND")
        else status.HTTP_409_CONFLICT
        if exc.code == "REPOSITORY_NOT_SET"
        else HTTP_422,
        code=exc.code,
        message=str(exc),
    )


async def _read_repository(session: AsyncSession, product: str) -> RepositoryRead:
    try:
        await code_repository.get_product(session, product)
    except code_repository.CodeRepositoryError as exc:
        raise _repository_error(exc) from exc
    row = await code_repository.app_row(session, product)
    rows = await code_repository.environment_rows(session, product)
    products = await ProductRepository(session).list_with_environments()
    keys = next(([e.key for e in p.environments] for p in products if p.key == product), [])
    environments = []
    for key in keys:
        env_row = rows.get(key)
        environments.append(
            RepositoryEnvironmentRead(
                environment=key,
                configured=env_row is not None,
                enabled=env_row.enabled if env_row else False,
                base_branch=env_row.base_branch if env_row else None,
                app_url=env_row.app_url if env_row else None,
                version_url=env_row.version_url if env_row else None,
                allow_writes=env_row.allow_writes if env_row else False,
                registered=bool(env_row and env_row.sdlc_registered_at),
                registered_at=env_row.sdlc_registered_at if env_row else None,
                sdlc_message=env_row.sdlc_message if env_row else None,
                updated_by=env_row.updated_by if env_row else None,
                updated_at=env_row.updated_at if env_row else None,
            )
        )
    fallback = None if row else code_repository.from_env(product)
    repo = (
        code_repository.CodeRepository(
            provider=row.provider,  # type: ignore[arg-type]  # the table's check constraint
            owner=row.owner,
            name=row.name,
            host_url=row.host_url,
        )
        if row
        else fallback
    )
    return RepositoryRead(
        product=product,
        configured=repo is not None,
        source=("app" if row else repo.source) if repo else None,
        provider=repo.provider if repo else None,
        owner=repo.owner if repo else None,
        name=repo.name if repo else None,
        host_url=repo.host_url if repo else None,
        updated_by=row.updated_by if row else None,
        updated_at=row.updated_at if row else None,
        environments=environments,
    )


@router.get("/{product}/repository", response_model=APIResponse[RepositoryRead])
async def read_repository(product: ProductKey, session: Session) -> APIResponse[RepositoryRead]:
    """Where the application's code fixes go, and each environment's branch and app addresses.
    Any signed-in user can read it (the console shows it read-only); only an Admin changes it."""
    return APIResponse(success=True, data=await _read_repository(session, product))


@router.put("/{product}/repository", response_model=APIResponse[RepositoryRead])
async def put_repository(
    product: ProductKey, body: RepositoryIn, session: Session, user: FreshAdmin, sdlc: Sdlc
) -> APIResponse[RepositoryRead]:
    """Set the application's code repository (GitHub, GitLab, Bitbucket Cloud or Azure DevOps).
    A changed repository replaces the old one at the SDLC service for every environment that is
    set up. Audited."""
    now = datetime.now(UTC)
    try:
        repository = code_repository.validate(
            body.provider, body.owner, body.name, host_url=body.host_url
        )
        replaced = await code_repository.set_repository(
            session, product, repository, actor=user.email, reason=body.reason, now=now
        )
        if replaced is not None:
            environments = list(await code_repository.environment_rows(session, product))
            await code_repository.unregister(sdlc, replaced, environments)
            await code_repository.register_all(session, sdlc, product, now=now)
    except code_repository.CodeRepositoryError as exc:
        raise _repository_error(exc) from exc
    await session.commit()
    return APIResponse(success=True, data=await _read_repository(session, product))


@router.delete("/{product}/repository", response_model=APIResponse[RepositoryRead])
async def delete_repository(
    product: ProductKey, body: RepositoryRemove, session: Session, user: FreshAdmin, sdlc: Sdlc
) -> APIResponse[RepositoryRead]:
    """Remove the setting made here and every environment's, and tell the SDLC service; the
    server's SDLC_REPOSITORIES entry applies again, if it has one. Audited."""
    try:
        removed = await code_repository.remove_repository(
            session, product, actor=user.email, reason=body.reason
        )
    except code_repository.CodeRepositoryError as exc:
        raise _repository_error(exc) from exc
    await session.commit()
    if removed is not None:
        await code_repository.unregister(sdlc, *removed)
    return APIResponse(success=True, data=await _read_repository(session, product))


@router.put(
    "/{product}/repository/environments/{environment}", response_model=APIResponse[RepositoryRead]
)
async def put_repository_environment(
    product: ProductKey,
    environment: EnvironmentKey,
    body: EnvironmentIn,
    session: Session,
    user: FreshAdmin,
    sdlc: Sdlc,
) -> APIResponse[RepositoryRead]:
    """Set one environment's use of the repository (on or off, base branch, app and version
    addresses, whether QA may write) and register it with the SDLC service. If the service
    cannot be reached the setting is kept, marked not yet registered. Audited."""
    now = datetime.now(UTC)
    try:
        values = code_repository.validate_environment(**body.model_dump(exclude={"reason"}))
        await code_repository.set_environment(
            session, product, environment, values, actor=user.email, reason=body.reason, now=now
        )
        await session.commit()
        await code_repository.register_environment(session, sdlc, product, environment, now=now)
    except code_repository.CodeRepositoryError as exc:
        raise _repository_error(exc) from exc
    await session.commit()
    return APIResponse(success=True, data=await _read_repository(session, product))


@router.post(
    "/{product}/repository/environments/{environment}/register",
    response_model=APIResponse[RepositoryRead],
)
async def register_repository_environment(
    product: ProductKey, environment: EnvironmentKey, session: Session, _admin: Admin, sdlc: Sdlc
) -> APIResponse[RepositoryRead]:
    """Register the environment with the SDLC service again (the retry after "saved, not yet
    registered")."""
    try:
        await code_repository.register_environment(
            session, sdlc, product, environment, now=datetime.now(UTC)
        )
    except code_repository.CodeRepositoryError as exc:
        raise _repository_error(exc) from exc
    await session.commit()
    return APIResponse(success=True, data=await _read_repository(session, product))


def _check(name: str, ok: bool, detail: str, latency_ms: int = 0) -> CheckRead:
    return CheckRead(name=name, ok=ok, detail=detail, latency_ms=latency_ms)


@router.post("/{product}/repository/test", response_model=APIResponse[list[CheckRead]])
async def test_repository(
    product: ProductKey,
    session: Session,
    _admin: Admin,
    sdlc: Sdlc,
    body: RepositoryTestIn | None = None,
) -> APIResponse[list[CheckRead]]:
    """Ask the SDLC service to check the repository: the app or token can reach it, the base
    branch exists and is protected. Nothing is saved."""
    body = body or RepositoryTestIn()
    try:
        await code_repository.get_product(session, product)
        if body.repository is not None:
            branch = body.base_branch or "main"
            repository: code_repository.CodeRepository | None = code_repository.validate(
                body.repository.provider,
                body.repository.owner,
                body.repository.name,
                branch,
                body.repository.host_url,
            )
        else:
            rows = await code_repository.environment_rows(session, product)
            env_row = rows.get(body.environment or "")
            if body.base_branch:
                branch = code_repository.validate_branch(body.base_branch)
            else:
                branch = env_row.base_branch if env_row else ""
            repository = await code_repository.resolve(session, product)
            if repository is not None and branch:
                repository = replace(repository, base_branch=branch)
    except code_repository.CodeRepositoryError as exc:
        if exc.code in ("PRODUCT_NOT_FOUND", "ENVIRONMENT_NOT_FOUND"):
            raise _repository_error(exc) from exc
        return APIResponse(success=True, data=[_check("Repository", False, str(exc))])
    if repository is None:
        return APIResponse(
            success=True,
            data=[_check("Repository", False, "No repository is set for this application yet")],
        )
    if not sdlc.configured:
        return APIResponse(
            success=True,
            data=[_check("SDLC service", False, "Not set up: the SDLC service is not configured")],
        )
    started = datetime.now(UTC)
    results = await code_repository.check_repository(sdlc, repository)
    took = int((datetime.now(UTC) - started).total_seconds() * 1000)
    return APIResponse(
        success=True, data=[_check(name, ok, detail, took) for name, ok, detail in results]
    )


@router.put("/{product}/{key}", response_model=APIResponse[AppSettingsRead])
async def set_setting(
    product: ProductKey,
    key: Annotated[str, Path(pattern=r"^[a-z_]{1,48}$")],
    body: SettingIn,
    session: Session,
    user: FreshAdmin,
) -> APIResponse[AppSettingsRead]:
    """Override a setting for the product, or for one environment, or (value null) go back to the
    server's. Audited."""
    try:
        await app_settings.set_value(
            session,
            product,
            body.environment,
            key,
            body.value,
            actor=user.email,
            reason=body.reason,
            now=datetime.now(UTC),
        )
    except app_settings.AppSettingError as exc:
        raise _error(exc) from exc
    await session.commit()
    return APIResponse(success=True, data=await _read(session, product))


async def _scope(
    session: AsyncSession, product: str, environment: str
) -> tuple[Product, Environment]:
    repo = ProductRepository(session)
    env = await repo.get_environment(product, environment)
    found = next((p for p in await repo.list_with_environments() if p.key == product), None)
    if env is None or found is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="ENVIRONMENT_NOT_FOUND",
            message=f"Aegis has no environment {environment} for {product}",
        )
    return found, env


@router.get("/{product}/{environment}/readiness", response_model=APIResponse[ReadinessRead])
async def read_readiness(
    product: ProductKey, environment: EnvironmentKey, session: Session, _admin: Admin
) -> APIResponse[ReadinessRead]:
    """How far the environment is set up, step by step, with where to fix each."""
    prod, env = await _scope(session, product, environment)
    result = await app_readiness.readiness_of(session, prod, env)
    return APIResponse(
        success=True,
        data=ReadinessRead(
            product=product,
            environment=environment,
            ready=result.ready,
            steps=[StepRead(**s.__dict__) for s in result.steps],
        ),
    )


@router.post(
    "/{product}/{environment}/readiness/{step}:test", response_model=APIResponse[list[CheckRead]]
)
async def test_step(
    product: ProductKey,
    environment: EnvironmentKey,
    step: Annotated[str, Path(pattern=r"^[a-z_]{1,32}$")],
    session: Session,
    _admin: Admin,
    box: Box,
    tester: Tester,
    sdlc: Sdlc,
) -> APIResponse[list[CheckRead]]:
    """Run one step's live check now (Loki, the probed components, the database login, the SDLC
    service, the notification channels). Nothing is saved."""
    if step not in app_readiness.TESTABLE:
        raise AppError(
            status_code=HTTP_422, code="NOT_TESTABLE", message=f"Step {step} has no test"
        )
    prod, env = await _scope(session, product, environment)
    checks = await app_readiness.run_test(
        session, prod, env, step, box=box, tester=tester, sdlc=sdlc
    )
    return APIResponse(success=True, data=[CheckRead(**c.__dict__) for c in checks])
