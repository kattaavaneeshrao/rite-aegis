"""An application's rules and actions, as an Admin adds and changes them in the Catalog
(story A-03).

After a pack import the database is the source of truth: these edits are what the pre-filter,
the decision gate and the planning agent use (the signals service reads the rules again every
SIGNALS_RULES_REFRESH_SECONDS). The same checks as a pack import apply: a rule's fix uses actions
that exist, with placeholders it can fill; an action's preview names its own parameters and its
parameters_schema is a JSON Schema.

Nothing is deleted, since incidents keep referring to the codes they fired on: turn a rule off
with its detection's `enabled`, an action with `enabled`. The platform's U01 and U02 aren't
editable. Every save is written to the audit ledger with what changed.
"""

import re
from datetime import UTC, datetime
from typing import Any

from fastapi import status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import HTTP_422, AppError
from app.models.catalog import Action, Rule
from app.models.product import Product
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.schemas.catalog import ActionWrite, RuleWrite
from app.services.packs import (
    ACTION_FIELDS,
    RULE_FIELDS,
    PackError,
    check_action_fields,
    check_plan,
    single_action,
)

RULE_CODE = re.compile(r"^F[0-9]{2,3}$")
ACTION_CODE = re.compile(r"^A[0-9]{2,3}$")


def _error(code: str, message: str, http: int = HTTP_422) -> AppError:
    return AppError(status_code=http, code=code, message=message)


def edited_version() -> str:
    """What a rule or action edited in the console shows instead of a pack version."""
    return f"console {datetime.now(UTC):%Y-%m-%d}"


async def _product(session: AsyncSession, key: str) -> Product:
    found = await session.scalar(select(Product).where(Product.key == key.upper()))
    if found is None:
        raise _error(
            "PRODUCT_NOT_FOUND",
            f"{key.upper()} is not in the product registry",
            status.HTTP_404_NOT_FOUND,
        )
    return found


def _changed(before: dict[str, Any] | None, after: dict[str, Any]) -> list[str]:
    return sorted(k for k in after if k != "pack_version" and (before or {}).get(k) != after[k])


async def save_rule(
    session: AsyncSession,
    product_key: str,
    code: str,
    body: RuleWrite,
    *,
    actor: AuditActor,
) -> Rule:
    """Add rule `code`, or change it. The caller commits."""
    if not RULE_CODE.match(code):
        raise _error("RULE_CODE", "A rule's code is F and two or three digits, e.g. F37")
    product = await _product(session, product_key)
    steps = [step.model_dump() for step in body.action_plan]
    action, parameters = single_action(steps)
    detection = body.detection.model_dump(mode="json", exclude_none=True)
    candidate = {
        "code": code,
        "action": action,
        "action_parameters": parameters,
        "action_plan": steps or None,
        "detection": detection,
    }
    codes = set(
        (
            await session.execute(select(Action.code).where(Action.product_id == product.id))
        ).scalars()
    )
    try:
        check_plan(candidate, f"rule {code}", codes, f"{product.key}'s actions")
    except PackError as exc:
        raise _error("RULE_INVALID", str(exc)) from exc
    after = {
        "name": body.name.strip(),
        "component": body.component.strip(),
        "signature": body.signature.strip(),
        "default_tier": body.default_tier,
        "default_priority": body.default_priority,
        "grouping_window_seconds": body.detection.grouping_window_seconds,
        "action_code": action,
        "action_parameters": parameters,
        "action_plan": steps or None,
        "enabled": body.detection.enabled,
        "detection": detection,
        "pack_version": edited_version(),
    }
    row = await session.scalar(
        select(Rule).where(Rule.product_id == product.id, Rule.code == code).with_for_update()
    )
    before = {name: getattr(row, name) for name in RULE_FIELDS} if row else None
    changed = _changed(before, after)
    if row is not None and not changed:
        raise _error("NOTHING_TO_CHANGE", "Nothing to change")
    if row is None:
        row = Rule(product_id=product.id, code=code, **after)
        session.add(row)
    else:
        for name, value in after.items():
            setattr(row, name, value)
    await session.flush()
    await AuditRepository(session).append_block(
        "RULE_SAVED",
        {"product": product.key, "code": code, "added": before is None, "changed": changed},
        actor=actor,
        target_type="rule",
        target_id=f"{product.key}/{code}",
        reason=body.reason,
    )
    return row


async def save_action(
    session: AsyncSession,
    product_key: str,
    code: str,
    body: ActionWrite,
    *,
    actor: AuditActor,
) -> Action:
    """Add action `code`, or change it. The caller commits. Which actions may run is still the
    allow-list under Governance."""
    if not ACTION_CODE.match(code):
        raise _error("ACTION_CODE", "An action's code is A and two or three digits, e.g. A07")
    product = await _product(session, product_key)
    after: dict[str, Any] = {
        "name": body.name.strip(),
        "description": body.description.strip(),
        "preview": body.preview.strip(),
        "endpoint_path": body.endpoint_path,
        "parameters_schema": body.parameters_schema,
        "precondition": body.precondition.strip(),
        "verification": body.verification.strip(),
        "rollback": body.rollback.strip(),
        "affected_systems": [s.strip() for s in body.affected_systems if s.strip()],
        "affects": list(dict.fromkeys(body.affects)),
        "enabled": body.enabled,
        "pack_version": edited_version(),
    }
    try:
        check_action_fields(
            {**{k: v for k, v in after.items() if k != "pack_version"}, "code": code},
            f"action {code}",
        )
    except PackError as exc:
        raise _error("ACTION_INVALID", str(exc)) from exc
    row = await session.scalar(
        select(Action).where(Action.product_id == product.id, Action.code == code).with_for_update()
    )
    before = {name: getattr(row, name) for name in ACTION_FIELDS} if row else None
    changed = _changed(before, after)
    if row is not None and not changed:
        raise _error("NOTHING_TO_CHANGE", "Nothing to change")
    if row is None:
        row = Action(product_id=product.id, code=code, **after)
        session.add(row)
    else:
        for name, value in after.items():
            setattr(row, name, value)
    await session.flush()
    await AuditRepository(session).append_block(
        "ACTION_SAVED",
        {"product": product.key, "code": code, "added": before is None, "changed": changed},
        actor=actor,
        target_type="action",
        target_id=f"{product.key}/{code}",
        reason=body.reason,
    )
    return row
