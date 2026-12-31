"""An application's log mapping and freshness schedule, in the database (story A-04).

An Admin sets them in the Catalog (or a pack import does); the signals service reads them when it
builds its pipeline, and builds it again when either changes (`revisions`). Until an application
has a log mapping its logs can't be read: its sources say so on the map. Without a freshness
schedule nothing is checked for missed loads.

Each save is checked first (app.signals.mapping.SignalMapping, app.signals.anomaly.freshness) and
written to the audit ledger with its reason.
"""

from datetime import UTC, datetime
from typing import Any, TypeVar

from fastapi import status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models.log_settings import FreshnessSchedule, LogMapping
from app.models.product import Product
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.signals.anomaly.freshness import FreshnessConfig
from app.signals.mapping import SignalMapping

Row = TypeVar("Row", LogMapping, FreshnessSchedule)


class LogSettingsError(ValueError):
    """Settings that can't be used; the message says where."""


def mapping_from(product: str, body: dict[str, Any]) -> SignalMapping:
    try:
        return SignalMapping.model_validate({**body, "product": product})
    except ValidationError as exc:
        raise LogSettingsError(_first(exc)) from exc


def freshness_from(body: dict[str, Any]) -> FreshnessConfig:
    try:
        return FreshnessConfig.model_validate(body)
    except ValidationError as exc:
        raise LogSettingsError(_first(exc)) from exc


def _first(exc: ValidationError) -> str:
    error = exc.errors()[0]
    where = ".".join(str(part) for part in error["loc"]) or "(top level)"
    return f"{where}: {error['msg']}"


def no_mapping(product: str) -> str:
    return f"{product} has no log mapping yet; an Admin sets one under Catalog, Log mapping"


async def _products(session: AsyncSession, keys: list[str]) -> dict[Any, str]:
    rows = await session.execute(select(Product.id, Product.key).where(Product.key.in_(keys)))
    # Not dict(rows): a Result has keys(), so dict() takes it for a mapping.
    return {row.id: row.key for row in rows}


async def read_mappings(
    session: AsyncSession, products: list[str]
) -> tuple[dict[str, SignalMapping], dict[str, str]]:
    """Each product's log mapping; a product without a valid one can't be read, and says why."""
    ids = await _products(session, products)
    rows = (
        await session.execute(select(LogMapping).where(LogMapping.product_id.in_(list(ids))))
    ).scalars()
    stored = {ids[row.product_id]: row.body for row in rows}
    mappings: dict[str, SignalMapping] = {}
    unmapped: dict[str, str] = {}
    for product in products:
        if product not in stored:
            unmapped[product] = no_mapping(product)
            continue
        try:
            mappings[product] = mapping_from(product, stored[product])
        except LogSettingsError as exc:
            unmapped[product] = f"{product}'s log mapping can't be used: {exc}"
    return mappings, unmapped


async def read_freshness(session: AsyncSession, products: list[str]) -> dict[str, FreshnessConfig]:
    """Each product's freshness schedule; none set is no tables."""
    ids = await _products(session, products)
    rows = (
        await session.execute(
            select(FreshnessSchedule).where(FreshnessSchedule.product_id.in_(list(ids)))
        )
    ).scalars()
    stored = {ids[row.product_id]: row.body for row in rows}
    configs: dict[str, FreshnessConfig] = {}
    for product in products:
        try:
            configs[product] = freshness_from(stored.get(product, {}))
        except LogSettingsError:
            configs[product] = FreshnessConfig()
    return configs


async def revisions(session: AsyncSession) -> tuple[tuple[str, str, int], ...]:
    """Which settings the pipeline was built from: a new one asks for a rebuild."""
    rows = []
    for kind, model in (("mapping", LogMapping), ("freshness", FreshnessSchedule)):
        found = await session.execute(
            select(Product.key, model.revision).join(Product, Product.id == model.product_id)
        )
        rows += [(kind, key, revision) for key, revision in found]
    return tuple(sorted(rows))


async def stored(session: AsyncSession, model: type[Row], product: str) -> Row | None:
    found: Row | None = await session.scalar(
        select(model).join(Product, Product.id == model.product_id).where(Product.key == product)
    )
    return found


async def _save(
    session: AsyncSession,
    model: type[Row],
    product: str,
    body: dict[str, Any],
    *,
    actor: AuditActor,
    reason: str,
    event: str,
) -> tuple[Row, bool]:
    """Write `body` if it differs. Returns the row and whether it changed."""
    found = await session.scalar(select(Product).where(Product.key == product.upper()))
    if found is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="PRODUCT_NOT_FOUND",
            message=f"{product.upper()} is not in the product registry",
        )
    row = await session.get(model, found.id, with_for_update=True)
    if row is not None and row.body == body:
        return row, False
    now = datetime.now(UTC)
    if row is None:
        row = model(
            product_id=found.id, body=body, revision=1, updated_by=actor.name, updated_at=now
        )
        session.add(row)
    else:
        row.body, row.revision = body, row.revision + 1
        row.updated_by, row.updated_at = actor.name, now
    await session.flush()
    await AuditRepository(session).append_block(
        event,
        {"product": found.key, "revision": row.revision},
        actor=actor,
        target_type="product",
        target_id=found.key,
        reason=reason,
    )
    return row, True


async def save_mapping(
    session: AsyncSession, product: str, body: dict[str, Any], *, actor: AuditActor, reason: str
) -> tuple[LogMapping, bool]:
    """Check and save an application's log mapping. The caller commits."""
    clean = {key: value for key, value in body.items() if key != "product"}
    mapping_from(product.upper(), clean)
    return await _save(
        session, LogMapping, product, clean, actor=actor, reason=reason, event="LOG_MAPPING_SAVED"
    )


async def save_freshness(
    session: AsyncSession, product: str, body: dict[str, Any], *, actor: AuditActor, reason: str
) -> tuple[FreshnessSchedule, bool]:
    """Check and save an application's freshness schedule. The caller commits."""
    config = freshness_from(body)
    return await _save(
        session,
        FreshnessSchedule,
        product,
        config.model_dump(mode="json"),
        actor=actor,
        reason=reason,
        event="FRESHNESS_SAVED",
    )
