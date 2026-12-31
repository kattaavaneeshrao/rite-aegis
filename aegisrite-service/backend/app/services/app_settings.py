"""Per-application settings an Admin can override (one Settings area).

Six server settings have a per-application value: the silence timeout (SILENCE_SECONDS), the
probe failures before a ticket (PROBE_FAILURES_BEFORE_INCIDENT), a new error type's quiet start
and lines before an incident (NEW_ERROR_QUIET_HOURS, NEW_ERROR_MIN_LINES), and Oversight's watch
length and check interval (SDLC_WATCH_SECONDS, SDLC_WATCH_CHECK_SECONDS). An override is for a
product (all of its environments) or for one environment; an environment's wins over its
product's, which wins over the server's .env value. Every change is audited.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.app_setting import AppSetting
from app.models.product import Environment, Product
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor


@dataclass(frozen=True)
class Spec:
    key: str
    label: str
    unit: str
    low: int
    high: int
    help: str


SPECS: dict[str, Spec] = {
    s.key: s
    for s in (
        Spec(
            "silence_seconds",
            "Silence timeout",
            "seconds",
            1,
            604_800,
            "A component that normally logs is called silent after this long without a line.",
        ),
        Spec(
            "probe_failures_before_incident",
            "Probe failures before a ticket",
            "failures",
            1,
            1_000,
            "A component that fails this many probes in a row raises an incident.",
        ),
        Spec(
            "new_error_quiet_hours",
            "Quiet start for new errors",
            "hours",
            0,
            720,
            "For this long after Aegis first sees an environment's errors it only learns their "
            "patterns, then opens incidents for new ones. 0 opens from the first error; use more "
            "for an application that logs many errors that are normal.",
        ),
        Spec(
            "new_error_min_lines",
            "Lines before a new error opens",
            "lines",
            1,
            10_000,
            "A new error pattern opens an incident once it has appeared this many times.",
        ),
        Spec(
            "sdlc_watch_seconds",
            "Oversight watch length",
            "seconds",
            1,
            2_592_000,
            "How long Oversight watches a fix reported resolved before it closes the incident.",
        ),
        Spec(
            "sdlc_watch_check_seconds",
            "Oversight check interval",
            "seconds",
            1,
            604_800,
            "How often Oversight looks for the error coming back during the watch.",
        ),
    )
}


class AppSettingError(Exception):
    """A change that can't be made; `code` is the API's error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def defaults() -> dict[str, int]:
    """The server's .env values."""
    return {key: int(getattr(settings, key)) for key in SPECS}


class AppOverrides:
    """Every override, in memory, for code that decides per product and environment (the signals
    service, which reloads it as it refreshes its sources)."""

    def __init__(self, values: Mapping[tuple[str, str, str], int] | None = None) -> None:
        # (product key, environment key or "" for all, setting key) -> value
        self._values = dict(values or {})

    def find(self, product: str, environment: str, key: str) -> int | None:
        """The override in force, the environment's before the product's; None if there is none."""
        for env in (environment, ""):
            found = self._values.get((product, env, key))
            if found is not None:
                return found
        return None

    def get(self, product: str, environment: str, key: str) -> int:
        found = self.find(product, environment, key)
        return defaults()[key] if found is None else found

    def __eq__(self, other: object) -> bool:
        return isinstance(other, AppOverrides) and self._values == other._values

    def __hash__(self) -> int:
        return hash(frozenset(self._values.items()))


async def load_overrides(session: AsyncSession) -> AppOverrides:
    rows = await session.execute(
        select(Product.key, Environment.key, AppSetting.key, AppSetting.value)
        .select_from(AppSetting)
        .join(Product, Product.id == AppSetting.product_id)
        .join(Environment, Environment.id == AppSetting.environment_id, isouter=True)
    )
    return AppOverrides({(p, e or "", k): v for p, e, k, v in rows.tuples()})


async def effective(
    session: AsyncSession, product_id: uuid.UUID, environment_id: uuid.UUID | None
) -> dict[str, int]:
    """The values in force for a product's environment: its own override, else the product's,
    else the server's."""
    values = defaults()
    found = list(
        (
            await session.execute(select(AppSetting).where(AppSetting.product_id == product_id))
        ).scalars()
    )
    for row in found:
        if row.environment_id is None:
            values[row.key] = row.value
    for row in found:
        if row.environment_id is not None and row.environment_id == environment_id:
            values[row.key] = row.value
    return values


async def effective_by_key(session: AsyncSession, product: str, environment: str) -> dict[str, int]:
    """The same, by product and environment key; the server's values when either is unknown."""
    ids = (
        await session.execute(
            select(Product.id, Environment.id)
            .join(Environment, Environment.product_id == Product.id)
            .where(Product.key == product, Environment.key == environment)
        )
    ).first()
    if ids is None:
        return defaults()
    return await effective(session, ids[0], ids[1])


async def _scope(
    session: AsyncSession, product: str, environment: str | None
) -> tuple[Product, Environment | None]:
    found = await session.scalar(select(Product).where(Product.key == product))
    if found is None:
        raise AppSettingError("PRODUCT_NOT_FOUND", f"Aegis has no application {product}")
    if not environment:
        return found, None
    env = await session.scalar(
        select(Environment).where(
            Environment.product_id == found.id, Environment.key == environment
        )
    )
    if env is None:
        raise AppSettingError(
            "ENVIRONMENT_NOT_FOUND", f"Aegis has no environment {environment} for {product}"
        )
    return found, env


async def _row(
    session: AsyncSession, product: Product, env: Environment | None, key: str
) -> AppSetting | None:
    where: ColumnElement[bool] = (
        AppSetting.environment_id == env.id if env else AppSetting.environment_id.is_(None)
    )
    found: AppSetting | None = await session.scalar(
        select(AppSetting).where(AppSetting.product_id == product.id, where, AppSetting.key == key)
    )
    return found


async def set_value(
    session: AsyncSession,
    product: str,
    environment: str | None,
    key: str,
    value: int | None,
    *,
    actor: str,
    reason: str,
    now: datetime,
) -> None:
    """Override `key` for the product (or one environment), or with None remove the override.
    Audited; the caller commits."""
    spec = SPECS.get(key)
    if spec is None:
        raise AppSettingError("SETTING_NOT_FOUND", f"There is no setting called {key}")
    if value is not None and not spec.low <= value <= spec.high:
        raise AppSettingError(
            "SETTING_OUT_OF_RANGE",
            f"{spec.label} must be between {spec.low} and {spec.high} {spec.unit}",
        )
    prod, env = await _scope(session, product, environment)
    row = await _row(session, prod, env, key)
    before = row.value if row else None
    if before == value:
        return
    if value is None:
        if row is None:
            raise RuntimeError("there is no saved setting to remove")
        await session.delete(row)
    elif row is None:
        session.add(
            AppSetting(
                product_id=prod.id,
                environment_id=env.id if env else None,
                key=key,
                value=value,
                updated_by=actor,
                updated_at=now,
            )
        )
    else:
        row.value, row.updated_by, row.updated_at = value, actor, now
    await AuditRepository(session).append_block(
        "APP_SETTING_CHANGED",
        {
            "product": product,
            "environment": environment or None,
            "setting": key,
            "from": before,
            "to": value,
        },
        actor=AuditActor.user(actor),
        target_type="app_setting",
        target_id=f"{product}/{environment or '*'}/{key}",
        reason=reason,
    )
    await session.flush()


@dataclass(frozen=True)
class SettingRow:
    key: str
    label: str
    unit: str
    help: str
    low: int
    high: int
    default: int
    # The product-wide override and each environment's, None where there is none.
    product_value: int | None
    environment_values: dict[str, int]


async def read_for_product(session: AsyncSession, product: str) -> list[SettingRow]:
    prod, _ = await _scope(session, product, None)
    rows = list(
        (
            await session.execute(select(AppSetting).where(AppSetting.product_id == prod.id))
        ).scalars()
    )
    env_keys = {
        e.id: e.key
        for e in (
            await session.execute(select(Environment).where(Environment.product_id == prod.id))
        ).scalars()
    }
    base = defaults()
    out: list[SettingRow] = []
    for spec in SPECS.values():
        mine = [r for r in rows if r.key == spec.key]
        out.append(
            SettingRow(
                key=spec.key,
                label=spec.label,
                unit=spec.unit,
                help=spec.help,
                low=spec.low,
                high=spec.high,
                default=base[spec.key],
                product_value=next((r.value for r in mine if r.environment_id is None), None),
                environment_values={
                    env_keys[r.environment_id]: r.value
                    for r in mine
                    if r.environment_id is not None and r.environment_id in env_keys
                },
            )
        )
    return out
