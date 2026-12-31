"""Adding an environment of a registered application (decision G15, story M-04).

    POST /api/v1/products/{product}/environments          an Admin, from the console
    python -m app.cli add-environment --product P --environment E --reason TEXT

An environment is added empty: its System Map starts with Aegis alone, and Aegis reads its logs
once an Admin adds its Loki to the map and saves it, and sends approved fixes to the Action
endpoint on that map. A new environment is Supervised (every fix needs a person's approval),
with `planning.propose` and `planning.execute` on. Adding one that exists changes nothing.
"""

import re
import uuid
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.feature_flag import FeatureFlag
from app.models.product import Environment, Product
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.services.feature_flags import PLANNING_EXECUTE, PLANNING_PROPOSE
from app.services.product_registry import RegistryError

ENVIRONMENT_KEY = re.compile(r"^[A-Z][A-Z0-9_]{0,31}$")
NEW_ENVIRONMENT_MODE = "supervised"
NEW_ENVIRONMENT_FLAGS = (PLANNING_PROPOSE, PLANNING_EXECUTE)


@dataclass(frozen=True)
class EnvironmentAdded:
    product: str
    environment: str
    created: bool


def environment_key(value: str) -> str:
    key = value.strip().upper()
    if not ENVIRONMENT_KEY.match(key):
        raise RegistryError(
            f"{value!r} isn't an environment key: capitals, digits and _, starting with a "
            "letter, up to 32 characters (e.g. DEV, STALLION_PROD)"
        )
    return key


async def add_environment(
    session: AsyncSession, product_key: str, env_key: str, *, actor: AuditActor, reason: str
) -> EnvironmentAdded:
    """Add the environment, or leave it as people set it if it exists. The caller commits.
    Raises RegistryError for an unknown product or a bad key."""
    env_key = environment_key(env_key)
    product = (
        await session.execute(select(Product).where(Product.key == product_key.strip().upper()))
    ).scalar_one_or_none()
    if product is None:
        raise RegistryError(f"{product_key.upper()} is not in the product registry")
    deleted_at = await session.scalar(
        select(Environment.deleted_at)
        .where(
            Environment.product_id == product.id,
            Environment.key == env_key,
            Environment.deleted_at.is_not(None),
        )
        .execution_options(include_deleted=True)
    )
    if deleted_at is not None:
        raise RegistryError(
            f"{product.key}/{env_key} was deleted on {deleted_at:%d %b %Y} and is kept as history "
            "(it had incidents): add the environment under another key"
        )
    existing = (
        await session.execute(
            select(Environment).where(
                Environment.product_id == product.id, Environment.key == env_key
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return EnvironmentAdded(product.key, env_key, False)
    last = (
        await session.execute(
            select(func.max(Environment.display_order)).where(Environment.product_id == product.id)
        )
    ).scalar_one()
    env = Environment(
        id=uuid.uuid4(),
        product_id=product.id,
        key=env_key,
        display_order=(last or 0) + 1,
        mode=NEW_ENVIRONMENT_MODE,
    )
    session.add(env)
    await session.flush()
    for flag in NEW_ENVIRONMENT_FLAGS:
        session.add(
            FeatureFlag(
                id=uuid.uuid4(),
                flag=flag,
                product_id=product.id,
                environment_id=env.id,
                enabled=True,
                updated_by=actor.name,
            )
        )
    await AuditRepository(session).append_block(
        "ENVIRONMENT_REGISTERED",
        {
            "product": product.key,
            "environment": env_key,
            "mode": NEW_ENVIRONMENT_MODE,
            "flags_on": list(NEW_ENVIRONMENT_FLAGS),
        },
        actor=actor,
        target_type="environment",
        target_id=f"{product.key}/{env_key}",
        reason=reason,
    )
    return EnvironmentAdded(product.key, env_key, True)
