"""Each environment's Detect agent mode, set by an Admin on the agent's card (19 Oct).

- off: the agent doesn't run; the fallback decides every candidate.
- shadow: the agent decides every candidate and its verdict is recorded beside the fallback's,
  which acts (the comparison, story 17).
- live: the agent's verdict acts; the fallback is recorded beside it, and decides whenever the
  agent is paused, slow or unsure.

It was .env's DETECTION_AGENT_MODE, one value for every environment. The worker reads it for each
candidate, so a change applies to the next one, with no restart.
"""

from dataclasses import dataclass
from typing import Literal, cast

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.product import Environment, Product
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor

DetectionMode = Literal["off", "shadow", "live"]
MODES: tuple[DetectionMode, ...] = ("off", "shadow", "live")


class DetectionModeError(Exception):
    """A change that can't be made; `code` is the API's error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class EnvironmentMode:
    product: str
    environment: str
    mode: DetectionMode


async def mode_of(session: AsyncSession, product: str, environment: str) -> DetectionMode:
    """The environment's mode; off for an environment that isn't registered."""
    found = await session.scalar(
        select(Environment.detection_mode)
        .join(Product, Product.id == Environment.product_id)
        .where(Product.key == product.upper(), Environment.key == environment.upper())
    )
    return cast(DetectionMode, found) if found in MODES else "off"


async def all_modes(session: AsyncSession) -> list[EnvironmentMode]:
    rows = await session.execute(
        select(Product.key, Environment.key, Environment.detection_mode)
        .join(Product, Product.id == Environment.product_id)
        .order_by(Product.key, Environment.display_order)
    )
    return [EnvironmentMode(p, e, cast(DetectionMode, m)) for p, e, m in rows]


async def runs_anywhere(session: AsyncSession) -> bool:
    """Whether the agent decides in any environment (it is off everywhere otherwise)."""
    return any(m.mode != "off" for m in await all_modes(session))


async def set_mode(
    session: AsyncSession,
    product: str,
    environment: str,
    mode: str,
    *,
    actor: str,
    reason: str,
) -> DetectionMode:
    """Set the environment's mode; returns the one it had. Audited; the caller commits."""
    if mode not in MODES:
        raise DetectionModeError("MODE_NOT_ALLOWED", f"A mode is one of {', '.join(MODES)}")
    env = await session.scalar(
        select(Environment)
        .join(Product, Product.id == Environment.product_id)
        .where(Product.key == product.upper(), Environment.key == environment.upper())
    )
    if env is None:
        raise DetectionModeError(
            "ENVIRONMENT_NOT_FOUND", f"{product.upper()}/{environment.upper()} isn't registered"
        )
    before = cast(DetectionMode, env.detection_mode)
    if before == mode:
        return before
    env.detection_mode = mode
    await AuditRepository(session).append_block(
        "DETECTION_MODE_CHANGED",
        {
            "product": product.upper(),
            "environment": environment.upper(),
            "from": before,
            "to": mode,
        },
        actor=AuditActor.user(actor),
        target_type="environment",
        target_id=f"{product.upper()}/{environment.upper()}",
        reason=reason,
    )
    await session.flush()
    return before
