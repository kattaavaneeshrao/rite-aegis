from typing import Annotated

from fastapi import APIRouter, Depends, Path, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.core.errors import HTTP_422, AppError
from app.repositories.product_repo import ProductRepository
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.product import (
    AllowListRead,
    AllowListUpdate,
    EnvironmentCreate,
    EnvironmentUpdate,
    ProductChanged,
    ProductCreate,
    ProductRead,
    ProductUpdate,
    RegistryDelete,
    RegistryDeleted,
)
from app.services import registry_admin
from app.services.environments import add_environment
from app.services.governance_service import change_environment, set_allow_list
from app.services.product_registry import RegistryError, register_in
from app.services.registry_admin import RegistryChangeError

router = APIRouter(prefix="/products", tags=["products"], dependencies=[Depends(get_current_user)])

Session = Annotated[AsyncSession, Depends(get_db)]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]


@router.get(
    "",
    response_model=APIResponse[list[ProductRead]],
    status_code=status.HTTP_200_OK,
)
async def list_products(session: Session) -> APIResponse[list[ProductRead]]:
    """List the product registry: every product with its environments in display order."""
    products = await ProductRepository(session).list_with_environments()
    return APIResponse(success=True, data=[ProductRead.model_validate(p) for p in products])


@router.post(
    "",
    response_model=APIResponse[ProductRead],
    status_code=status.HTTP_201_CREATED,
)
async def create_product(
    body: ProductCreate, session: Session, user: FreshAdmin
) -> APIResponse[ProductRead]:
    """Register an application for Aegis to monitor (story 34), with an empty action allow-list
    and the platform's U01 and U02. Its environments, then its rules and actions (a pack file or
    the Catalog), are added next, by an Admin. Audited."""
    try:
        done = await register_in(
            session,
            body.key,
            body.name,
            actor=AuditActor.user(user.email),
            reason=body.reason,
        )
    except RegistryError as exc:
        raise AppError(
            status_code=HTTP_422,
            code="PRODUCT_NOT_REGISTERED",
            message=str(exc),
        ) from exc
    if not done.created:
        await session.rollback()
        raise AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="PRODUCT_EXISTS",
            message=f"{done.product} is already registered",
        )
    await session.commit()
    return APIResponse(success=True, data=await _product(session, done.product))


@router.post(
    "/{product}/environments",
    response_model=APIResponse[ProductRead],
    status_code=status.HTTP_201_CREATED,
)
async def create_environment(
    product: Annotated[str, Path(pattern=r"^[A-Z][A-Z0-9_]{1,31}$")],
    body: EnvironmentCreate,
    session: Session,
    user: FreshAdmin,
) -> APIResponse[ProductRead]:
    """Add an environment for Aegis to watch (story M-04). It starts Supervised, with an empty
    System Map: Aegis reads its logs once its map has a saved Loki, and sends approved fixes to
    the map's Action endpoint. Adding one that exists changes nothing. Audited."""
    try:
        added = await add_environment(
            session, product, body.key, actor=AuditActor.user(user.email), reason=body.reason
        )
    except RegistryError as exc:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND
            if "not in the product registry" in str(exc)
            else HTTP_422,
            code="ENVIRONMENT_NOT_ADDED",
            message=str(exc),
        ) from exc
    await session.commit()
    return APIResponse(success=True, data=await _product(session, added.product))


@router.patch(
    "/{product}/environments/{environment}",
    response_model=APIResponse[ProductRead],
)
async def update_environment(
    product: Annotated[str, Path(pattern=r"^[A-Z][A-Z0-9_]{1,31}$")],
    environment: Annotated[str, Path(pattern=r"^[A-Z][A-Z0-9_]{0,31}$")],
    body: EnvironmentUpdate,
    session: Session,
    user: FreshAdmin,
) -> APIResponse[ProductRead]:
    """Change an environment's key, its mode, or both. Autonomous needs an Action endpoint saved
    on its map; a key changes only while nothing runs in the environment. Audited, with the
    reason."""
    actor = AuditActor.user(user.email)
    if body.key is not None:
        try:
            renamed = await registry_admin.rename_environment(
                session, product, environment, new_key=body.key, actor=actor, reason=body.reason
            )
        except (RegistryChangeError, RegistryError) as exc:
            await session.rollback()
            raise _refused(exc) from exc
        await session.commit()
        environment = renamed.key.split("/", 1)[1]
    if body.mode is not None:
        await change_environment(
            session,
            product=product,
            environment=environment,
            mode=body.mode,
            actor=actor,
            reason=body.reason,
        )
    return APIResponse(success=True, data=await _product(session, product))


@router.patch("/{product}", response_model=APIResponse[ProductChanged])
async def update_product(
    product: Annotated[str, Path(pattern=r"^[A-Z][A-Z0-9_]{1,31}$")],
    body: ProductUpdate,
    session: Session,
    user: FreshAdmin,
) -> APIResponse[ProductChanged]:
    """Change an application's display name, its key, or both. A key changes only while nothing
    runs for the application (no open incident, pending approval or code fix). The answer's notes
    list what lives outside the database and was not changed. Audited with the reason."""
    try:
        done = await registry_admin.update_product(
            session,
            product,
            new_key=body.key,
            new_name=body.name,
            actor=AuditActor.user(user.email),
            reason=body.reason,
        )
    except (RegistryChangeError, RegistryError) as exc:
        await session.rollback()
        raise _refused(exc) from exc
    await session.commit()
    return APIResponse(
        success=True,
        data=ProductChanged(product=await _product(session, done.key), notes=done.notes),
    )


@router.delete("/{product}", response_model=APIResponse[RegistryDeleted])
async def delete_product(
    product: Annotated[str, Path(pattern=r"^[A-Z][A-Z0-9_]{1,31}$")],
    body: RegistryDelete,
    session: Session,
    user: FreshAdmin,
) -> APIResponse[RegistryDeleted]:
    """Delete an application; `confirm` is its key, typed back. With no incident ever raised it is
    removed with its environments, maps, rules, actions and settings, and its key is free again.
    With incidents it is kept as history: hidden everywhere, its incidents kept in the database.
    Its running workflows are stopped. Audited with the reason."""
    try:
        done = await registry_admin.delete_product(
            session,
            product,
            confirm=body.confirm,
            actor=AuditActor.user(user.email),
            reason=body.reason,
        )
    except RegistryChangeError as exc:
        await session.rollback()
        raise _refused(exc) from exc
    await session.commit()
    stopped = await registry_admin.stop_workflows(
        done.workflows, f"{product} deleted: {body.reason}"
    )
    return APIResponse(
        success=True, data=RegistryDeleted.model_validate(registry_admin.describe(done, stopped))
    )


@router.delete("/{product}/environments/{environment}", response_model=APIResponse[RegistryDeleted])
async def delete_environment(
    product: Annotated[str, Path(pattern=r"^[A-Z][A-Z0-9_]{1,31}$")],
    environment: Annotated[str, Path(pattern=r"^[A-Z][A-Z0-9_]{0,31}$")],
    body: RegistryDelete,
    session: Session,
    user: FreshAdmin,
) -> APIResponse[RegistryDeleted]:
    """Delete one environment; `confirm` is its key, typed back. Removed for real when no incident
    was raised in it, else kept as history. Its running workflows are stopped. Audited."""
    try:
        done = await registry_admin.delete_environment(
            session,
            product,
            environment,
            confirm=body.confirm,
            actor=AuditActor.user(user.email),
            reason=body.reason,
        )
    except RegistryChangeError as exc:
        await session.rollback()
        raise _refused(exc) from exc
    await session.commit()
    stopped = await registry_admin.stop_workflows(
        done.workflows, f"{product}/{environment} deleted: {body.reason}"
    )
    return APIResponse(
        success=True, data=RegistryDeleted.model_validate(registry_admin.describe(done, stopped))
    )


def _refused(exc: RegistryChangeError | RegistryError) -> AppError:
    if isinstance(exc, RegistryChangeError):
        return AppError(status_code=exc.status, code=exc.code, message=exc.message)
    return AppError(status_code=HTTP_422, code="INVALID_KEY", message=str(exc))


@router.put("/{product}/allow-list", response_model=APIResponse[AllowListRead])
async def update_allow_list(
    product: Annotated[str, Path(pattern=r"^[A-Z][A-Z0-9_]{1,31}$")],
    body: AllowListUpdate,
    session: Session,
    user: FreshAdmin,
) -> APIResponse[AllowListRead]:
    """Which of the application's actions may be proposed and run, decided by an Admin under
    Governance. A new application allows none. Audited with the reason."""
    actions = await set_allow_list(
        session,
        product=product,
        actions=body.actions,
        actor=AuditActor.user(user.email),
        reason=body.reason,
    )
    return APIResponse(success=True, data=AllowListRead(product=product, actions=actions))


async def _product(session: AsyncSession, key: str) -> ProductRead:
    found = next(
        p for p in await ProductRepository(session).list_with_environments() if p.key == key
    )
    return ProductRead.model_validate(found)
