import uuid

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.feature_flag import FeatureFlag

# Flags in use. Each new behaviour checks one per product and environment.
PLANNING_PROPOSE = "planning.propose"
# Phase 2: requesting approval for, and running, actions (decision E1).
PLANNING_EXECUTE = "planning.execute"


async def is_enabled(
    session: AsyncSession,
    flag: str,
    *,
    product_id: uuid.UUID,
    environment_id: uuid.UUID,
) -> bool:
    """Whether `flag` is on for this environment. The most specific row wins; no row means off."""
    stmt = (
        select(FeatureFlag.enabled)
        .where(
            FeatureFlag.flag == flag,
            or_(FeatureFlag.product_id.is_(None), FeatureFlag.product_id == product_id),
            or_(
                FeatureFlag.environment_id.is_(None),
                FeatureFlag.environment_id == environment_id,
            ),
        )
        .order_by(
            FeatureFlag.environment_id.is_(None),
            FeatureFlag.product_id.is_(None),
        )
        .limit(1)
    )
    enabled = (await session.execute(stmt)).scalar_one_or_none()
    return bool(enabled)
