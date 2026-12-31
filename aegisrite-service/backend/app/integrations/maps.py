"""Each environment's System Map in the database: the saved version, the Admin's draft, the
components' secrets, Test connection and Save (system-map-design.md, sections 2 to 4).

The routes in api/v1/maps.py call these; so do the readers of the saved map (the signals service,
the executor, the model gateway and the kb client), through `saved_components`.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.integrations.document import (
    MapDocument,
    changes,
    check_component,
    check_document,
    empty_document,
    fingerprint,
    readiness,
)
from app.integrations.secrets import SecretBox, hint
from app.integrations.testers import ConnectionResult, ConnectionTester
from app.integrations.types import TYPES, destination
from app.models.product import Environment
from app.models.system_map import MapDraft, MapDraftSecret, MapSecret, MapVersion
from app.repositories.audit_repo import AuditRepository
from app.schemas.audit import AuditActor


class MapError(Exception):
    """A request about a map that can't be done; `code` is the API's error code."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


# --- reading ---


async def latest(session: AsyncSession, environment_id: uuid.UUID) -> MapVersion | None:
    found: MapVersion | None = await session.scalar(
        select(MapVersion)
        .where(MapVersion.environment_id == environment_id)
        .order_by(MapVersion.number.desc())
        .limit(1)
    )
    return found


async def versions(session: AsyncSession, environment_id: uuid.UUID) -> list[MapVersion]:
    rows = await session.execute(
        select(MapVersion)
        .where(MapVersion.environment_id == environment_id)
        .order_by(MapVersion.number.desc())
    )
    return list(rows.scalars())


async def draft_of(session: AsyncSession, environment_id: uuid.UUID) -> MapDraft | None:
    return await session.get(MapDraft, environment_id)


@dataclass(frozen=True)
class SecretInfo:
    set: bool
    hint: str
    pending: bool  # changed in the draft, not saved yet


async def _live_secrets(session: AsyncSession, environment_id: uuid.UUID) -> list[MapSecret]:
    return list(
        (
            await session.execute(
                select(MapSecret).where(MapSecret.environment_id == environment_id)
            )
        ).scalars()
    )


async def _draft_secrets(session: AsyncSession, environment_id: uuid.UUID) -> list[MapDraftSecret]:
    return list(
        (
            await session.execute(
                select(MapDraftSecret).where(MapDraftSecret.environment_id == environment_id)
            )
        ).scalars()
    )


async def _moved(session: AsyncSession, environment_id: uuid.UUID) -> set[str]:
    """Components whose draft points somewhere other than the saved map does. Their saved
    secrets were given for the old address, so the draft must not use them: the Admin enters
    them again for the new one (otherwise Test connection would send them to it)."""
    draft = await draft_of(session, environment_id)
    current = await latest(session, environment_id)
    if draft is None or current is None:
        return set()
    saved = {c["id"]: c for c in current.body["components"]}
    moved: set[str] = set()
    for component in draft.body["components"]:
        before = saved.get(component["id"])
        if before is None:
            continue
        kind = TYPES.get(component["type"])
        if (
            kind is None
            or before["type"] != component["type"]
            or destination(kind, before["values"]) != destination(kind, component["values"])
        ):
            moved.add(component["id"])
    return moved


async def moved_secret_fields(
    session: AsyncSession, environment_id: uuid.UUID, component_id: str
) -> list[str]:
    """The saved secrets of a component whose address changed in the draft, that the draft
    hasn't set again and the component still uses."""
    if component_id not in await _moved(session, environment_id):
        return []
    draft = await draft_of(session, environment_id)
    if draft is None:
        raise RuntimeError("the draft map could not be read back")
    component = next(c for c in draft.body["components"] if c["id"] == component_id)
    kind = TYPES[component["type"]]
    replaced = {
        row.field
        for row in await _draft_secrets(session, environment_id)
        if row.component_id == component_id
    }
    needed = {
        spec.key
        for spec in kind.secret_fields()
        if spec.when is None or component["values"].get(spec.when[0]) == spec.when[1]
    }
    return sorted(
        row.field
        for row in await _live_secrets(session, environment_id)
        if row.component_id == component_id and row.field in needed and row.field not in replaced
    )


async def secret_infos(
    session: AsyncSession, environment_id: uuid.UUID, *, draft: bool
) -> dict[str, dict[str, SecretInfo]]:
    """component id -> field -> whether it is set, its hint, and whether the draft changed it."""
    infos: dict[str, dict[str, SecretInfo]] = {}
    moved = await _moved(session, environment_id) if draft else set()
    for row in await _live_secrets(session, environment_id):
        if row.component_id in moved:
            continue
        infos.setdefault(row.component_id, {})[row.field] = SecretInfo(True, row.hint, False)
    if draft:
        for pending in await _draft_secrets(session, environment_id):
            infos.setdefault(pending.component_id, {})[pending.field] = SecretInfo(
                pending.sealed is not None, pending.hint if pending.sealed is not None else "", True
            )
    return infos


async def secret_states(
    session: AsyncSession, environment_id: uuid.UUID, *, draft: bool
) -> dict[str, dict[str, str | None]]:
    """component id -> field -> a marker that changes whenever the secret does (for test
    fingerprints), or None when cleared."""
    states: dict[str, dict[str, str | None]] = {}
    moved = await _moved(session, environment_id) if draft else set()
    for row in await _live_secrets(session, environment_id):
        if row.component_id in moved:
            continue
        states.setdefault(row.component_id, {})[row.field] = f"live:{row.set_at.isoformat()}"
    if draft:
        for pending in await _draft_secrets(session, environment_id):
            states.setdefault(pending.component_id, {})[pending.field] = (
                f"draft:{pending.set_at.isoformat()}" if pending.sealed is not None else None
            )
    return states


async def opened_secrets(
    session: AsyncSession,
    environment_id: uuid.UUID,
    component_id: str,
    box: SecretBox,
    *,
    draft: bool,
) -> dict[str, str]:
    """A component's secrets in clear, to test or use a connection. Never logged or returned.
    In the draft, saved secrets of a component whose address changed are left out."""
    found: dict[str, str] = {}
    moved = await _moved(session, environment_id) if draft else set()
    for row in await _live_secrets(session, environment_id):
        if row.component_id == component_id and component_id not in moved:
            found[row.field] = box.open(row.sealed)
    if draft:
        for draft_row in await _draft_secrets(session, environment_id):
            if draft_row.component_id != component_id:
                continue
            if draft_row.sealed is None:
                found.pop(draft_row.field, None)
            else:
                found[draft_row.field] = box.open(draft_row.sealed)
    return found


async def saved_components(
    session: AsyncSession, environment_id: uuid.UUID, box: SecretBox, *, types: set[str]
) -> list[tuple[dict[str, Any], dict[str, str]]]:
    """The saved map's components of `types`, each with its secrets in clear: what the signals
    service, executor, gateway and kb client read."""
    version = await latest(session, environment_id)
    if version is None:
        return []
    wanted = [c for c in version.body["components"] if c["type"] in types]
    return [
        (c, await opened_secrets(session, environment_id, c["id"], box, draft=False))
        for c in wanted
    ]


# --- the draft ---


async def start_draft(
    session: AsyncSession, environment: Environment, actor: str, *, from_number: int | None = None
) -> MapDraft:
    if await draft_of(session, environment.id) is not None:
        raise MapError(
            "DRAFT_EXISTS", "This environment already has a draft; continue or discard it"
        )
    current = await latest(session, environment.id)
    if from_number is None:
        body = current.body if current else empty_document()
    else:
        source = await session.scalar(
            select(MapVersion).where(
                MapVersion.environment_id == environment.id, MapVersion.number == from_number
            )
        )
        if source is None:
            raise MapError("VERSION_NOT_FOUND", f"There is no version {from_number}")
        body = source.body
    draft = MapDraft(
        updated_at=datetime.now(UTC),
        environment_id=environment.id,
        base_version=current.number if current else 0,
        body=body,
        tests={},
        revision=1,
        updated_by=actor,
    )
    session.add(draft)
    await session.flush()
    return draft


async def _require_draft(session: AsyncSession, environment_id: uuid.UUID) -> MapDraft:
    draft = await draft_of(session, environment_id)
    if draft is None:
        raise MapError("NO_DRAFT", "Start a draft first")
    return draft


async def write_draft(
    session: AsyncSession,
    environment: Environment,
    document: MapDocument,
    revision: int,
    actor: str,
) -> MapDraft:
    """Replace the draft's components and links. `revision` is the draft the Admin edited: if
    someone else changed it meanwhile, nothing is written."""
    draft = await _require_draft(session, environment.id)
    if revision != draft.revision:
        raise MapError(
            "DRAFT_CHANGED",
            "Someone else changed this draft; reload it and make your change again",
            {"revision": draft.revision},
        )
    draft.body = check_document(document)
    ids = {c["id"] for c in draft.body["components"]}
    draft.tests = {cid: t for cid, t in draft.tests.items() if cid in ids}
    draft.revision += 1
    draft.updated_by = actor
    draft.updated_at = datetime.now(UTC)
    await session.execute(
        delete(MapDraftSecret).where(
            MapDraftSecret.environment_id == environment.id, MapDraftSecret.component_id.not_in(ids)
        )
    )
    await session.flush()
    return draft


def _component(draft: MapDraft, component_id: str) -> dict[str, Any]:
    component: dict[str, Any] | None = next(
        (c for c in draft.body["components"] if c["id"] == component_id), None
    )
    if component is None:
        raise MapError("COMPONENT_NOT_FOUND", f"No component {component_id} in the draft")
    return component


async def write_secret(
    session: AsyncSession,
    environment: Environment,
    component_id: str,
    field: str,
    value: str | None,
    actor: str,
    box: SecretBox,
) -> MapDraft:
    """Set (or, with None, clear) one secret setting in the draft. It reaches the live map on
    Save; the value is sealed at once and never kept in clear."""
    draft = await _require_draft(session, environment.id)
    component = _component(draft, component_id)
    spec = TYPES[component["type"]].spec(field)
    if spec is None or spec.kind != "secret":
        raise MapError(
            "NOT_A_SECRET", f"{field} isn't a secret setting of {TYPES[component['type']].name}"
        )
    if value is not None and not 1 <= len(value) <= spec.max_length:
        raise MapError("SECRET_INVALID", f"{spec.label}: 1 to {spec.max_length} characters")
    row = await session.scalar(
        select(MapDraftSecret).where(
            MapDraftSecret.environment_id == environment.id,
            MapDraftSecret.component_id == component_id,
            MapDraftSecret.field == field,
        )
    )
    if row is None:
        row = MapDraftSecret(
            environment_id=environment.id, component_id=component_id, field=field, set_by=actor
        )
        session.add(row)
    row.sealed = box.seal(value) if value is not None else None
    row.hint = hint(value) if value is not None else ""
    row.set_by = actor
    row.set_at = datetime.now(UTC)
    draft.revision += 1
    draft.updated_by = actor
    draft.updated_at = datetime.now(UTC)
    await session.flush()
    return draft


async def run_test(
    session: AsyncSession,
    environment: Environment,
    component_id: str,
    box: SecretBox,
    tester: ConnectionTester,
) -> ConnectionResult:
    """Test one draft component's connection with its draft settings, and keep the result with
    the fingerprint it was run against, so a later edit makes it stale."""
    draft = await _require_draft(session, environment.id)
    component = _component(draft, component_id)
    if not TYPES[component["type"]].testable:
        raise MapError("NOT_TESTABLE", f"{TYPES[component['type']].name} has no connection to test")
    stale = await moved_secret_fields(session, environment.id, component_id)
    if stale:
        raise MapError(
            "SECRET_NEEDS_REENTRY",
            "The address changed, so the saved secret is not sent to it: enter "
            f"{', '.join(stale)} again for the new address, then test",
            {"fields": stale},
        )
    secrets = await opened_secrets(session, environment.id, component_id, box, draft=True)
    result = await tester.test(component["type"], component["values"], secrets)
    states = (await secret_states(session, environment.id, draft=True)).get(component_id, {})
    draft.tests = {
        **draft.tests,
        component_id: {
            "ok": result.ok,
            "detail": result.detail,
            "latency_ms": result.latency_ms,
            "at": datetime.now(UTC).isoformat(),
            "fingerprint": fingerprint(component, states),
        },
    }
    await session.flush()
    return result


async def check_draft(
    session: AsyncSession, environment: Environment, draft: MapDraft
) -> dict[str, Any]:
    """Everything the editor shows about the draft: each component's checks, what stops Save,
    what saving changes, and the readiness checklist."""
    current = await latest(session, environment.id)
    saved = {c["id"]: c for c in (current.body["components"] if current else [])}
    states = await secret_states(session, environment.id, draft=True)
    pending = {row.component_id for row in await _draft_secrets(session, environment.id)}
    checks = {
        c["id"]: check_component(
            c,
            saved=saved.get(c["id"]),
            secrets=states.get(c["id"], {}),
            secrets_changed=c["id"] in pending,
            test=draft.tests.get(c["id"]),
        )
        for c in draft.body["components"]
    }
    blockers = [b for check in checks.values() for b in check.blockers]
    said = changes(current.body if current else None, draft.body)
    said += [f"{_name(draft, cid)}: secret settings changed" for cid in sorted(pending)]
    return {
        "checks": checks,
        "blockers": blockers,
        "changes": said,
        "readiness": readiness(draft.body),
        "stale": (current.number if current else 0) != draft.base_version,
    }


def _name(draft: MapDraft, component_id: str) -> str:
    return next(
        (c["name"] for c in draft.body["components"] if c["id"] == component_id), component_id
    )


async def save(
    session: AsyncSession, environment: Environment, reason: str, actor: str, *, label: str
) -> MapVersion:
    """Make the draft the live map, as the next version, if nothing stops it. Secrets the draft
    set or cleared are applied; those of removed components go. Written to the audit ledger
    (what changed, never a secret)."""
    draft = await _require_draft(session, environment.id)
    checked = await check_draft(session, environment, draft)
    if checked["stale"]:
        raise MapError(
            "MAP_CHANGED",
            "Someone saved this map since your draft began; discard it and start again",
        )
    if checked["blockers"]:
        raise MapError(
            "MAP_NOT_READY", "Fix these before saving", {"blockers": checked["blockers"]}
        )
    if not checked["changes"]:
        raise MapError("NOTHING_TO_SAVE", "The draft is the same as the saved map")
    number = (
        int(
            await session.scalar(
                select(func.coalesce(func.max(MapVersion.number), 0)).where(
                    MapVersion.environment_id == environment.id
                )
            )
            or 0
        )
        + 1
    )
    # Each component's last passing test: this draft's where it counts, else the saved one's
    # for a component that didn't change.
    previous = await latest(session, environment.id)
    earlier = previous.tests if previous else {}
    tests: dict[str, Any] = {}
    for cid, check in checked["checks"].items():
        test = draft.tests.get(cid)
        if test and check.test_counts:
            tests[cid] = {"ok": True, "detail": test["detail"], "at": test["at"]}
        elif not check.changed and cid in earlier:
            tests[cid] = earlier[cid]
    moved = await _moved(session, environment.id)  # before the new version exists
    version = MapVersion(
        environment_id=environment.id,
        number=number,
        body=draft.body,
        tests=tests,
        saved_by=actor,
        saved_at=datetime.now(UTC),
        reason=reason,
    )
    session.add(version)

    ids = {c["id"] for c in draft.body["components"]}
    for cid in moved:
        # Saved secrets given for the old address don't carry over to the new one.
        await session.execute(
            delete(MapSecret).where(
                MapSecret.environment_id == environment.id, MapSecret.component_id == cid
            )
        )
    live = {
        (row.component_id, row.field): row for row in await _live_secrets(session, environment.id)
    }
    for row in await _draft_secrets(session, environment.id):
        current = live.get((row.component_id, row.field))
        if row.sealed is None:
            if current is not None:
                await session.delete(current)
        elif current is None:
            session.add(
                MapSecret(
                    environment_id=environment.id,
                    component_id=row.component_id,
                    field=row.field,
                    sealed=row.sealed,
                    hint=row.hint,
                    set_by=row.set_by,
                    set_at=row.set_at,
                )
            )
        else:
            current.sealed, current.hint, current.set_by, current.set_at = (
                row.sealed,
                row.hint,
                row.set_by,
                row.set_at,
            )
    await session.execute(
        delete(MapSecret).where(
            MapSecret.environment_id == environment.id, MapSecret.component_id.not_in(ids)
        )
    )
    await session.execute(
        delete(MapDraftSecret).where(MapDraftSecret.environment_id == environment.id)
    )
    await session.delete(draft)
    await AuditRepository(session).append_block(
        "SYSTEM_MAP_SAVED",
        {"version": number, "changes": checked["changes"][:50]},
        actor=AuditActor.user(actor),
        target_type="system_map",
        target_id=f"{label} v{number}",
        reason=reason,
    )
    await session.flush()
    return version


async def discard(session: AsyncSession, environment: Environment) -> None:
    draft = await _require_draft(session, environment.id)
    await session.execute(
        delete(MapDraftSecret).where(MapDraftSecret.environment_id == environment.id)
    )
    await session.delete(draft)
    await session.flush()


def component_view(
    component: Mapping[str, Any], secrets: Mapping[str, SecretInfo]
) -> dict[str, Any]:
    """A component as the API shows it: its values, and for each secret setting only whether it
    is set and its hint."""
    component_type = TYPES[component["type"]]
    return {
        **component,
        "secrets": {
            spec.key: {
                "set": bool(info and info.set),
                "hint": info.hint if info else "",
                "pending": bool(info and info.pending),
            }
            for spec in component_type.secret_fields()
            for info in [secrets.get(spec.key)]
        },
    }
