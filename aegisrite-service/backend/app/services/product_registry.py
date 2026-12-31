"""Registering an application for Aegis to monitor (story 34, decision G37).

    python -m app.cli register-product --product OTHERAPP --name "Other App"

or, by an Admin in the console, POST /api/v1/products. Aegis monitors many applications; each is
a product in the registry. Registering one creates:
- the product;
- the planning agent's control for it, with an **empty action allow-list**: nothing can be
  proposed to run for a new application until an Admin allows its actions in Governance;
- the platform's rules U01 and U02 (decision G9), which the rule-free checks raise.

Its own rules and actions come from a pack file an Admin imports, or are added in the Catalog
(story A-03).

Its environments are added by an Admin (POST /products/{product}/environments, or
`python -m app.cli add-environment`), and their logs are read from the Loki on each one's saved
System Map (story M-04). Running this again changes nothing that exists.
"""

import re
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.agent import Agent, AgentControl
from app.models.product import Product
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.services.packs import ensure_platform_rules

PRODUCT_KEY = re.compile(r"^[A-Z][A-Z0-9_]{1,31}$")
PLANNING_AGENT = "planning"
EMPTY_LIMITS: dict[str, Any] = {
    "per_hour": None,
    "per_action_entities": None,
    "windows": [],
    "freezes": [],
}


class RegistryError(ValueError):
    pass


@dataclass(frozen=True)
class ProductRegistered:
    product: str
    created: bool
    control_created: bool


def product_key(value: str) -> str:
    key = value.strip().upper()
    if not PRODUCT_KEY.match(key):
        raise RegistryError(
            f"{value!r} isn't a product key: capitals, digits and _, starting with a letter, "
            "2 to 32 characters (e.g. RITESYNC)"
        )
    return key


async def register_product(
    session_factory: async_sessionmaker[AsyncSession],
    key: str,
    name: str,
    *,
    actor: AuditActor,
) -> ProductRegistered:
    async with session_factory() as session:
        done = await register_in(session, key, name, actor=actor)
        await session.commit()
    return done


async def register_in(
    session: AsyncSession,
    key: str,
    name: str,
    *,
    actor: AuditActor,
    reason: str | None = None,
) -> ProductRegistered:
    """Register the application in the caller's session; the caller commits."""
    key = product_key(key)
    if not name.strip():
        raise RegistryError("give the application a name")
    deleted_at = await session.scalar(
        select(Product.deleted_at)
        .where(Product.key == key, Product.deleted_at.is_not(None))
        .execution_options(include_deleted=True)
    )
    if deleted_at is not None:
        raise RegistryError(
            f"{key} was deleted on {deleted_at:%d %b %Y} and is kept as history "
            "(it had incidents): "
            "register the application under another key"
        )
    product = (
        await session.execute(select(Product).where(Product.key == key))
    ).scalar_one_or_none()
    created = product is None
    if product is None:
        product = Product(id=uuid.uuid4(), key=key, name=name.strip())
        session.add(product)
        await session.flush()

    control_created = await _ensure_control(session, product, actor)
    await ensure_platform_rules(session, product.id)
    if created or control_created:
        await AuditRepository(session).append_block(
            "PRODUCT_REGISTERED",
            {
                "product": key,
                "name": product.name,
                "created": created,
                "allow_list": [],
            },
            actor=actor,
            target_type="product",
            target_id=key,
            reason=reason or f"Monitor {product.name}",
        )
    return ProductRegistered(key, created, control_created)


async def _ensure_control(session: AsyncSession, product: Product, actor: AuditActor) -> bool:
    agent = (
        await session.execute(select(Agent).where(Agent.key == PLANNING_AGENT))
    ).scalar_one_or_none()
    if agent is None:
        return False
    found = (
        await session.execute(
            select(AgentControl).where(
                AgentControl.agent_id == agent.id,
                AgentControl.product_id == product.id,
                AgentControl.environment_id.is_(None),
            )
        )
    ).scalar_one_or_none()
    if found is not None:
        return False
    session.add(
        AgentControl(
            agent_id=agent.id,
            product_id=product.id,
            environment_id=None,
            paused=False,
            forced_shadow=False,
            allow_list=[],
            limits=EMPTY_LIMITS,
            updated_by=actor.name,
        )
    )
    return True
