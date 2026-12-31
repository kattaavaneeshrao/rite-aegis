"""Edit and delete applications and environments (Admins, from Applications & Environments).

Delete. An application or environment is removed for real when no incident ever named it: its
maps, rules, actions, settings and the signal, detection and narrative rows that name it go with
it, and its key can be registered again. One that has incidents is deleted softly: the row is
marked deleted (who, when, why) and stays, with its incidents and their history, in the database;
every query hides it from then on (app/models/soft_delete.py), so the console no longer shows it
and Aegis stops working on it. Either way the person types the key back to confirm, and the
running workflows of its open incidents, approvals and SDLC watches are stopped once the change
is committed (stop_workflows).

Rename. The display name changes at any time. A key changes only while nothing runs for it (no
open incident, pending approval, SDLC work or watch): running workflows send work to task queues
named after the key. Every table that names it by key is updated, with the workflow ids and
grouping keys built from it. The audit ledger is never rewritten: earlier blocks keep the old key
and a new block records the rename. What lives outside the database (the SDLC_REPOSITORIES entry,
a pack folder, the Kafka topics, the Loki read position) is listed in the result's notes.

Every change is audited with the reason. The caller commits.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Table, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.approval import Approval
from app.models.base import Base
from app.models.catalog import Action, Rule
from app.models.incident import TERMINAL_STATES, Incident
from app.models.product import Environment, Product
from app.models.sdlc import ACTIVE_STATUSES, WATCHING, SdlcWatch, SdlcWorkItem
from app.models.soft_delete import INCLUDE_DELETED
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor
from app.services.environments import environment_key
from app.services.packs import PACKS_DIR
from app.services.product_registry import product_key

logger = logging.getLogger(__name__)

_ALL = {INCLUDE_DELETED: True}
# id columns built from the keys:
# incident:P:E:rule:entity, detect:P:E:group, and the grouping key P:E:rule:entity
_WORKFLOW_COLUMNS = (
    ("incidents", "workflow_id"),
    ("incidents", "grouping_key"),
    ("detection_candidates", "workflow_id"),
    ("detection_decisions", "workflow_id"),
    ("detection_decisions", "incident_workflow_id"),
    ("agent_runs", "workflow_id"),
)


class RegistryChangeError(Exception):
    """Refused, with the HTTP status and code the API answers with."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass
class Deleted:
    """What a delete did: `removed` (nothing referred to it) or `kept_as_history` (soft)."""

    kind: str
    key: str
    incidents: int = 0
    rows: dict[str, int] = field(default_factory=dict)
    workflows: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


@dataclass
class Renamed:
    key: str
    name: str | None = None
    notes: list[str] = field(default_factory=list)


def _keyed_tables(*, with_environment: bool) -> list[Table]:
    tables = [t for t in Base.metadata.sorted_tables if "product" in t.c]
    if with_environment:
        tables = [t for t in tables if "environment" in t.c]
    # leaves first: a table that references another (approvals -> incidents) is emptied before it
    return list(reversed(tables))


async def _product(session: AsyncSession, key: str) -> Product:
    found = await session.scalar(select(Product).where(Product.key == key.strip().upper()))
    if found is None:
        raise RegistryChangeError(
            404, "PRODUCT_NOT_FOUND", f"{key.upper()} is not a registered application"
        )
    return found


async def _environment(session: AsyncSession, product: Product, key: str) -> Environment:
    found = await session.scalar(
        select(Environment).where(
            Environment.product_id == product.id, Environment.key == key.strip().upper()
        )
    )
    if found is None:
        raise RegistryChangeError(
            404, "ENVIRONMENT_NOT_FOUND", f"{product.key} has no environment {key.upper()}"
        )
    return found


def _confirm(typed: str, expected: str) -> None:
    if typed.strip().upper() != expected:
        raise RegistryChangeError(
            422, "CONFIRMATION_MISMATCH", f"type {expected} to confirm the delete"
        )


async def _count(session: AsyncSession, statement: Any) -> int:
    return int(await session.scalar(statement.execution_options(**_ALL)) or 0)


async def _running_workflows(
    session: AsyncSession, product: Product, environment: Environment | None
) -> list[str]:
    """Workflow ids of the open incidents, pending approvals and SDLC watches in scope."""
    scope = [Incident.product_id == product.id]
    if environment is not None:
        scope.append(Incident.environment_id == environment.id)
    ids: list[str] = list(
        (
            await session.scalars(
                select(Incident.workflow_id)
                .where(*scope, Incident.status.not_in(TERMINAL_STATES))
                .execution_options(**_ALL)
            )
        ).all()
    )
    approvals = select(Approval.workflow_id).where(
        Approval.product == product.key, Approval.state == "pending"
    )
    if environment is not None:
        approvals = approvals.where(Approval.environment == environment.key)
    ids += (await session.scalars(approvals.execution_options(**_ALL))).all()
    in_scope = select(Incident.id).where(*scope)
    ids += (
        await session.scalars(
            select(SdlcWatch.workflow_id)
            .where(SdlcWatch.incident_id.in_(in_scope), SdlcWatch.status == WATCHING)
            .execution_options(**_ALL)
        )
    ).all()
    return sorted(set(ids))


async def _running_work(
    session: AsyncSession, product: Product, environment: Environment | None
) -> dict[str, int]:
    """What keeps a key from changing: open incidents, pending approvals, SDLC work, watches."""
    scope = [Incident.product_id == product.id]
    if environment is not None:
        scope.append(Incident.environment_id == environment.id)
    in_scope = select(Incident.id).where(*scope)
    approvals = (
        select(func.count())
        .select_from(Approval)
        .where(Approval.product == product.key, Approval.state == "pending")
    )
    if environment is not None:
        approvals = approvals.where(Approval.environment == environment.key)
    found = {
        "open incidents": await _count(
            session,
            select(func.count())
            .select_from(Incident)
            .where(*scope, Incident.status.not_in(TERMINAL_STATES)),
        ),
        "pending approvals": await _count(session, approvals),
        "code fixes in progress": await _count(
            session,
            select(func.count())
            .select_from(SdlcWorkItem)
            .where(
                SdlcWorkItem.incident_id.in_(in_scope), SdlcWorkItem.status.in_(ACTIVE_STATUSES)
            ),
        ),
        "watches after a fix": await _count(
            session,
            select(func.count())
            .select_from(SdlcWatch)
            .where(SdlcWatch.incident_id.in_(in_scope), SdlcWatch.status == WATCHING),
        ),
    }
    return {what: n for what, n in found.items() if n}


def _mark_deleted(
    row: Product | Environment, actor: AuditActor, reason: str, now: datetime
) -> None:
    row.deleted_at = now
    row.deleted_by = actor.name
    row.delete_reason = reason


# ---- delete -----------------------------------------------------------------------------


async def delete_product(
    session: AsyncSession, key: str, *, confirm: str, actor: AuditActor, reason: str
) -> Deleted:
    """Delete an application: for real when no incident ever named it, else softly (as history)."""
    product = await _product(session, key)
    _confirm(confirm, product.key)
    incidents = await _count(
        session, select(func.count()).select_from(Incident).where(Incident.product_id == product.id)
    )
    workflows = await _running_workflows(session, product, None)
    environments = list(
        (
            await session.scalars(
                select(Environment)
                .where(Environment.product_id == product.id)
                .execution_options(**_ALL)
            )
        ).all()
    )
    done = Deleted(
        kind="kept_as_history" if incidents else "removed", key=product.key, incidents=incidents
    )
    if incidents:
        now = datetime.now(UTC)
        _mark_deleted(product, actor, reason, now)
        for env in environments:
            if env.deleted_at is None:
                _mark_deleted(env, actor, reason, now)
        done.workflows = workflows
    else:
        for table in _keyed_tables(with_environment=False):
            result = await session.execute(delete(table).where(table.c.product == product.key))
            if result.rowcount:  # type: ignore[attr-defined]
                done.rows[table.name] = result.rowcount  # type: ignore[attr-defined]
        for model in (Rule, Action, Environment):
            result = await session.execute(delete(model).where(model.product_id == product.id))
            if result.rowcount:  # type: ignore[attr-defined]
                done.rows[model.__tablename__] = result.rowcount  # type: ignore[attr-defined]
        # its maps, settings, flags, agent controls and log settings cascade with it
        await session.execute(delete(Product).where(Product.id == product.id))
        done.workflows = workflows
    await AuditRepository(session).append_block(
        "PRODUCT_DELETED",
        {
            "product": product.key,
            "name": product.name,
            "kept_as_history": bool(incidents),
            "incidents": incidents,
            "environments": [e.key for e in environments],
            "rows_removed": done.rows,
            "workflows_to_stop": len(workflows),
        },
        actor=actor,
        target_type="product",
        target_id=product.key,
        reason=reason,
    )
    done.notes = _outside_notes(product.key, deleted=True)
    return done


async def delete_environment(
    session: AsyncSession,
    product_key_: str,
    env_key: str,
    *,
    confirm: str,
    actor: AuditActor,
    reason: str,
) -> Deleted:
    """Delete one environment: for real when no incident ever named it, else softly."""
    product = await _product(session, product_key_)
    env = await _environment(session, product, env_key)
    _confirm(confirm, env.key)
    incidents = await _count(
        session, select(func.count()).select_from(Incident).where(Incident.environment_id == env.id)
    )
    workflows = await _running_workflows(session, product, env)
    done = Deleted(
        kind="kept_as_history" if incidents else "removed",
        key=f"{product.key}/{env.key}",
        incidents=incidents,
    )
    if incidents:
        _mark_deleted(env, actor, reason, datetime.now(UTC))
    else:
        for table in _keyed_tables(with_environment=True):
            result = await session.execute(
                delete(table).where(table.c.product == product.key, table.c.environment == env.key)
            )
            if result.rowcount:  # type: ignore[attr-defined]
                done.rows[table.name] = result.rowcount  # type: ignore[attr-defined]
        # its map versions, drafts, secrets, probes, flags, settings and agent controls cascade
        await session.execute(delete(Environment).where(Environment.id == env.id))
    done.workflows = workflows
    await AuditRepository(session).append_block(
        "ENVIRONMENT_DELETED",
        {
            "product": product.key,
            "environment": env.key,
            "kept_as_history": bool(incidents),
            "incidents": incidents,
            "rows_removed": done.rows,
            "workflows_to_stop": len(workflows),
        },
        actor=actor,
        target_type="environment",
        target_id=f"{product.key}/{env.key}",
        reason=reason,
    )
    done.notes = [
        f"Aegis no longer reads {product.key}/{env.key}'s logs; "
        "its Loki read position is left on disk."
    ]
    return done


# ---- rename -------------------------------------------------------------------------------------


async def update_product(
    session: AsyncSession,
    key: str,
    *,
    new_key: str | None,
    new_name: str | None,
    actor: AuditActor,
    reason: str,
) -> Renamed:
    """Change an application's display name, its key, or both."""
    product = await _product(session, key)
    old_key, old_name = product.key, product.name
    target = product_key(new_key) if new_key else old_key
    name = new_name.strip() if new_name is not None else old_name
    if not name:
        raise RegistryChangeError(422, "NAME_REQUIRED", "give the application a name")
    if target == old_key and name == old_name:
        raise RegistryChangeError(422, "NOTHING_TO_CHANGE", "the key and the name are as they are")
    done = Renamed(key=target, name=name)
    if target != old_key:
        await _refuse_running(session, product, None, f"{old_key}'s key")
        taken = await session.scalar(
            select(Product.id).where(Product.key == target).execution_options(**_ALL)
        )
        if taken is not None:
            raise RegistryChangeError(
                409,
                "KEY_TAKEN",
                f"{target} is the key of another application (or of a deleted one)",
            )
        for table in _keyed_tables(with_environment=False):
            await session.execute(
                update(table).where(table.c.product == old_key).values(product=target)
            )
        await _rewrite_ids(session, f"{old_key}:", f"{target}:")
        await session.execute(update(Product).where(Product.id == product.id).values(key=target))
        done.notes = _outside_notes(old_key, deleted=False, new_key=target)
    product.name = name
    await AuditRepository(session).append_block(
        "PRODUCT_RENAMED" if target != old_key else "PRODUCT_UPDATED",
        {"from": {"key": old_key, "name": old_name}, "to": {"key": target, "name": name}},
        actor=actor,
        target_type="product",
        target_id=target,
        reason=reason,
    )
    return done


async def rename_environment(
    session: AsyncSession,
    product_key_: str,
    env_key: str,
    *,
    new_key: str,
    actor: AuditActor,
    reason: str,
) -> Renamed:
    """Change an environment's key, while nothing runs for it."""
    product = await _product(session, product_key_)
    env = await _environment(session, product, env_key)
    old, target = env.key, environment_key(new_key)
    if target == old:
        raise RegistryChangeError(422, "NOTHING_TO_CHANGE", f"{old} is already its key")
    await _refuse_running(session, product, env, f"{product.key}/{old}'s key")
    taken = await session.scalar(
        select(Environment.id)
        .where(Environment.product_id == product.id, Environment.key == target)
        .execution_options(**_ALL)
    )
    if taken is not None:
        raise RegistryChangeError(
            409, "KEY_TAKEN", f"{product.key} already has (or had) an environment {target}"
        )
    for table in _keyed_tables(with_environment=True):
        await session.execute(
            update(table)
            .where(table.c.product == product.key, table.c.environment == old)
            .values(environment=target)
        )
    await _rewrite_ids(session, f"{product.key}:{old}:", f"{product.key}:{target}:")
    await session.execute(update(Environment).where(Environment.id == env.id).values(key=target))
    await AuditRepository(session).append_block(
        "ENVIRONMENT_RENAMED",
        {"product": product.key, "from": old, "to": target},
        actor=actor,
        target_type="environment",
        target_id=f"{product.key}/{target}",
        reason=reason,
    )
    return Renamed(
        key=f"{product.key}/{target}",
        notes=[
            f"Aegis reads {product.key}/{target}'s logs from the start of its Loki look-back again."
        ],
    )


async def _refuse_running(
    session: AsyncSession, product: Product, environment: Environment | None, what: str
) -> None:
    running = await _running_work(session, product, environment)
    if running:
        listed = ", ".join(f"{n} {kind}" for kind, n in running.items())
        raise RegistryChangeError(
            409,
            "RENAME_BLOCKED",
            f"{what} cannot change while work runs for it ({listed}): their workflows send work "
            "to queues named after the key. Close or finish them first.",
        )


async def _rewrite_ids(session: AsyncSession, old: str, new: str) -> None:
    """Rewrite the ids built from the keys: incident:P:E:..., detect:P:E:..., P:E:... (grouping)."""
    tables = Base.metadata.tables
    for table_name, column_name in _WORKFLOW_COLUMNS:
        column = tables[table_name].c[column_name]
        for prefix in ("incident:", "detect:", ""):
            before, after = f"{prefix}{old}", f"{prefix}{new}"
            await session.execute(
                update(tables[table_name])
                .where(func.left(column, len(before)) == before)
                .values({column_name: func.concat(after, func.substr(column, len(before) + 1))})
            )


def _outside_notes(key: str, *, deleted: bool, new_key: str | None = None) -> list[str]:
    """What lives outside the database and is not changed here."""
    notes: list[str] = []
    configured = {k.upper() for k in settings.sdlc_repositories}
    if key in configured:
        notes.append(
            f"SDLC_REPOSITORIES in .env still has an entry for {key}: "
            + (
                "remove it."
                if deleted
                else f"rename it to {new_key}, or code fixes for it are refused."
            )
        )
    if (PACKS_DIR / key.lower()).is_dir():
        notes.append(
            f"backend/packs/{key.lower()} is a pack folder in the repository"
            + (
                " and stays."
                if deleted
                else f": rename it to {new_key.lower() if new_key else ''} to keep using it."
            )
        )
    notes.append(
        f"Kafka topics named after {key} are left as they are"
        + (" (no topic is deleted)." if deleted else f"; new ones are made for {new_key}.")
    )
    return notes


async def stop_workflows(ids: list[str], reason: str) -> tuple[int, int]:
    """Terminate the workflows, after the delete is committed. One that has ended already is
    skipped. Returns (stopped, not stopped): Core may be unreachable, which the answer says."""
    if not ids:
        return 0, 0
    from temporalio.service import RPCError, RPCStatusCode

    from app.core.core_client import get_core_client

    try:
        client = await get_core_client()
    except Exception:
        logger.warning("Core unreachable: %d workflows of a deleted scope not stopped", len(ids))
        return 0, len(ids)
    stopped = failed = 0
    for workflow_id in ids:
        try:
            await client.get_workflow_handle(workflow_id).terminate(reason=reason[:500])
            stopped += 1
        except RPCError as exc:
            if exc.status != RPCStatusCode.NOT_FOUND:
                logger.warning("could not stop workflow %s: %s", workflow_id, exc)
                failed += 1
    return stopped, failed


def describe(done: Deleted, stopped: tuple[int, int]) -> dict[str, Any]:
    """The API's answer to a delete."""
    notes = list(done.notes)
    if stopped[1]:
        notes.append(
            f"{stopped[1]} running workflow(s) could not be stopped (Core unreachable or refused): "
            "they end at their own timeouts and change nothing that is shown."
        )
    return {
        "kind": done.kind,
        "key": done.key,
        "incidents_kept": done.incidents,
        "rows_removed": done.rows,
        "workflows_stopped": stopped[0],
        "notes": notes,
    }
