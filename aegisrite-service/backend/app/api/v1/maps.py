"""Each environment's System Map (stories M-02, M-03; system-map-design.md).

Anyone signed in reads the saved map. Only Admins see and change the draft; saving it needs a
sign-in from the last STEP_UP_MINUTES and a reason, and is written to the audit ledger. A draft
is saved only when every component it added or changed has passed Test connection.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.models import LINKABLE_AGENTS
from app.api.deps import fresh_http_hosts, get_current_user, get_db, require_any_role
from app.core.errors import HTTP_422, AppError
from app.integrations import maps
from app.integrations.document import DocumentError, empty_document, readiness
from app.integrations.secrets import SecretBox, SecretsUnavailableError, secret_box
from app.integrations.status import (
    ComponentStatus,
    OpenIncident,
    ProbeSeen,
    Status,
    component_statuses,
    link_statuses,
)
from app.integrations.testers import ConnectionTester
from app.integrations.types import NEEDS, TYPES
from app.models.incident import TERMINAL_STATES, Incident
from app.models.product import Environment
from app.models.system_map import ComponentProbe, MapDraft
from app.repositories.agent_repo import AgentRepository, agent_status
from app.repositories.product_repo import ProductRepository
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.system_map import (
    CheckRead,
    ComponentTypesRead,
    DraftComponentRead,
    DraftInfo,
    DraftRead,
    DraftWrite,
    LinkRead,
    LiveComponentRead,
    LiveLinkRead,
    MapRead,
    ReadinessRead,
    SaveIn,
    SecretWrite,
    StartDraftIn,
    TestOutcome,
    TestRead,
    VersionRead,
)
from app.services.health_reads import component_services, source_of
from app.services.kb_health import kb_health

router = APIRouter(prefix="/maps", tags=["system map"], dependencies=[Depends(fresh_http_hosts)])

Session = Annotated[AsyncSession, Depends(get_db)]
SignedIn = Annotated[CurrentUser, Depends(get_current_user)]
Admin = Annotated[CurrentUser, Depends(require_any_role("Admin"))]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]
KEY = r"^[A-Z][A-Z0-9_]{0,31}$"
ProductKey = Annotated[str, Path(pattern=KEY)]
EnvironmentKey = Annotated[str, Path(pattern=KEY)]
ComponentId = Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9-]{0,39}$")]
FieldKey = Annotated[str, Path(pattern=r"^[a-z_]{1,64}$")]

STATUS = {
    "DRAFT_EXISTS": status.HTTP_409_CONFLICT,
    "NO_DRAFT": status.HTTP_404_NOT_FOUND,
    "DRAFT_CHANGED": status.HTTP_409_CONFLICT,
    "COMPONENT_NOT_FOUND": status.HTTP_404_NOT_FOUND,
    "VERSION_NOT_FOUND": status.HTTP_404_NOT_FOUND,
    "NOT_A_SECRET": HTTP_422,
    "SECRET_INVALID": HTTP_422,
    "NOT_TESTABLE": HTTP_422,
    "SECRET_NEEDS_REENTRY": HTTP_422,
    "MAP_CHANGED": status.HTTP_409_CONFLICT,
    "MAP_NOT_READY": status.HTTP_409_CONFLICT,
    "NOTHING_TO_SAVE": status.HTTP_409_CONFLICT,
}


def get_secret_box() -> SecretBox:
    """The key that seals components' secrets; tests replace it."""
    try:
        return secret_box()
    except SecretsUnavailableError as exc:
        raise AppError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="SECRETS_UNAVAILABLE",
            message=str(exc),
        ) from exc


def get_tester() -> ConnectionTester:
    """Runs Test connection; tests replace it with one that answers from a mock transport."""
    return ConnectionTester()


Box = Annotated[SecretBox, Depends(get_secret_box)]
Tester = Annotated[ConnectionTester, Depends(get_tester)]


def _error(exc: maps.MapError) -> AppError:
    return AppError(
        status_code=STATUS.get(exc.code, status.HTTP_409_CONFLICT),
        code=exc.code,
        message=str(exc),
        details=exc.details,
    )


async def _environment(session: AsyncSession, product: str, environment: str) -> Environment:
    found = await ProductRepository(session).get_environment(product, environment)
    if found is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="ENVIRONMENT_NOT_FOUND",
            message=f"Aegis has no environment {environment} for {product}",
        )
    return found


async def _open_incidents(
    session: AsyncSession, product: str, environment: str
) -> list[OpenIncident]:
    rows = await session.execute(
        select(Incident).where(
            Incident.product == product,
            Incident.environment == environment,
            Incident.status.not_in((*TERMINAL_STATES, "SUSPECTED")),
        )
    )
    found: list[OpenIncident] = []
    for incident in rows.scalars():
        evidence = (incident.diagnostic_pack or {}).get("evidence")
        components = frozenset(
            str(line["component"])
            for line in (evidence if isinstance(evidence, list) else [])
            if isinstance(line, dict) and line.get("component")
        )
        found.append(
            OpenIncident(
                str(incident.id), incident.rule_id, incident.priority, incident.title, components
            )
        )
    return found


async def _probes(
    session: AsyncSession, environment_id: uuid.UUID, now: datetime
) -> dict[str, ProbeSeen]:
    """Each component's last probe, while current: one older than a few of its intervals means
    nobody is probing it now, and says nothing."""
    rows = await session.execute(
        select(ComponentProbe).where(ComponentProbe.environment_id == environment_id)
    )
    return {
        row.component_id: ProbeSeen(row.ok, row.detail, row.failing_since)
        for row in rows.scalars()
        if now - row.checked_at <= timedelta(seconds=3 * row.interval_seconds + 60)
    }


async def _kb(body: dict[str, Any]) -> ProbeSeen | None:
    """Aegis's knowledge base's health, asked only when the map shows it."""
    if not any(c["type"] == "kb" for c in body.get("components", [])):
        return None
    health = await kb_health()
    return ProbeSeen(health.ok, health.detail)


async def _statuses(
    session: AsyncSession,
    product: str,
    environment: Environment,
    body: dict[str, Any],
    tests: dict[str, Any],
) -> tuple[dict[str, ComponentStatus], dict[str, Status], list[str]]:
    """Each component's and link's status, and the log names seen in the last day that no box
    on the map lists (story M-08), so the map's gaps show."""
    now = datetime.now(UTC)
    probes = await _probes(session, environment.id, now)
    environment_key = environment.key
    components = await component_services(session, product, environment_key, now)
    agents = {
        agent.name: agent_status(agent, now, needs_model=agent.key in LINKABLE_AGENTS)
        for agent in await AgentRepository(session).list_agents()
        if agent.deployed
    }
    statuses = component_statuses(
        body,
        incidents=await _open_incidents(session, product, environment_key),
        logged={c.name for c in components},
        silent={c.name for c in components if c.state == "silent"},
        agents=agents,
        source=await source_of(session, product, environment_key, now),
        tests=tests,
        probes=probes,
        kb=await _kb(body),
    )
    on_map = {
        name
        for c in body.get("components", [])
        for name in c.get("values", {}).get("components", [])
    }
    unmapped = sorted({c.name for c in components} - on_map)
    return statuses, link_statuses(body, statuses), unmapped


async def _map_read(session: AsyncSession, product: str, environment: Environment) -> MapRead:
    version = await maps.latest(session, environment.id)
    body = version.body if version else empty_document()
    infos = await maps.secret_infos(session, environment.id, draft=False)
    draft = await maps.draft_of(session, environment.id)
    statuses, link_states, unmapped = await _statuses(
        session, product, environment, body, version.tests if version else {}
    )
    return MapRead(
        product=product,
        environment=environment.key,
        version=version.number if version else None,
        saved_by=version.saved_by if version else None,
        saved_at=version.saved_at if version else None,
        reason=version.reason if version else None,
        components=[
            LiveComponentRead.model_validate(
                {
                    **maps.component_view(c, infos.get(c["id"], {})),
                    "status": statuses[c["id"]].status,
                    "reasons": statuses[c["id"]].reasons,
                    "incident_ids": statuses[c["id"]].incident_ids,
                }
            )
            for c in body["components"]
        ],
        links=[
            LiveLinkRead.model_validate({**link, "status": link_states[link["id"]]})
            for link in body["links"]
        ],
        readiness=[ReadinessRead.model_validate(r) for r in readiness(body)],
        unmapped_log_components=unmapped,
        draft=DraftInfo(updated_by=draft.updated_by, updated_at=draft.updated_at)
        if draft
        else None,
    )


async def draft_read(
    session: AsyncSession, product: str, environment: Environment, draft: MapDraft
) -> DraftRead:
    checked = await maps.check_draft(session, environment, draft)
    infos = await maps.secret_infos(session, environment.id, draft=True)
    components: list[DraftComponentRead] = []
    for component in draft.body["components"]:
        check = checked["checks"][component["id"]]
        test: dict[str, Any] | None = draft.tests.get(component["id"])
        components.append(
            DraftComponentRead.model_validate(
                {
                    **maps.component_view(component, infos.get(component["id"], {})),
                    "check": CheckRead(
                        changed=check.changed,
                        missing=check.missing,
                        addresses=check.addresses,
                        test_needed=check.test_needed,
                        blockers=check.blockers,
                    ),
                    "test": TestRead(
                        ok=test["ok"],
                        detail=test["detail"],
                        latency_ms=test["latency_ms"],
                        at=test["at"],
                        counts=check.test_counts,
                    )
                    if test
                    else None,
                }
            )
        )
    return DraftRead(
        product=product,
        environment=environment.key,
        base_version=draft.base_version,
        revision=draft.revision,
        updated_by=draft.updated_by,
        updated_at=draft.updated_at,
        components=components,
        links=[LinkRead.model_validate(link) for link in draft.body["links"]],
        blockers=checked["blockers"],
        changes=checked["changes"],
        readiness=[ReadinessRead.model_validate(r) for r in checked["readiness"]],
        stale=checked["stale"],
    )


@router.get("/types", response_model=APIResponse[ComponentTypesRead])
async def component_types(_: SignedIn) -> APIResponse[ComponentTypesRead]:
    """The palette: every component type and its settings, and what Aegis needs."""
    return APIResponse(
        success=True,
        data=ComponentTypesRead(
            types=[t.public() for t in TYPES.values()],
            needs=[{"need": n, "label": label, "without": without} for n, label, without in NEEDS],
        ),
    )


@router.get("/{product}/{environment}", response_model=APIResponse[MapRead])
async def saved_map(
    product: ProductKey, environment: EnvironmentKey, session: Session, _: SignedIn
) -> APIResponse[MapRead]:
    """The environment's saved map (only Aegis on it until the first save)."""
    env = await _environment(session, product, environment)
    return APIResponse(success=True, data=await _map_read(session, product, env))


@router.get("/{product}/{environment}/versions", response_model=APIResponse[list[VersionRead]])
async def map_versions(
    product: ProductKey, environment: EnvironmentKey, session: Session, _: SignedIn
) -> APIResponse[list[VersionRead]]:
    env = await _environment(session, product, environment)
    rows = await maps.versions(session, env.id)
    return APIResponse(
        success=True,
        data=[
            VersionRead(
                number=v.number,
                saved_by=v.saved_by,
                saved_at=v.saved_at,
                reason=v.reason,
                components=len(v.body["components"]),
                links=len(v.body["links"]),
            )
            for v in rows
        ],
    )


@router.post(
    "/{product}/{environment}/draft",
    response_model=APIResponse[DraftRead],
    status_code=status.HTTP_201_CREATED,
)
async def start_draft(
    product: ProductKey,
    environment: EnvironmentKey,
    body: StartDraftIn,
    session: Session,
    user: Admin,
) -> APIResponse[DraftRead]:
    """Start editing: a draft of the saved map, or of an earlier version to roll back to."""
    env = await _environment(session, product, environment)
    try:
        draft = await maps.start_draft(session, env, user.email, from_number=body.from_version)
    except maps.MapError as exc:
        raise _error(exc) from exc
    await session.commit()
    return APIResponse(success=True, data=await draft_read(session, product, env, draft))


@router.get("/{product}/{environment}/draft", response_model=APIResponse[DraftRead])
async def get_draft(
    product: ProductKey, environment: EnvironmentKey, session: Session, _: Admin
) -> APIResponse[DraftRead]:
    env = await _environment(session, product, environment)
    draft = await maps.draft_of(session, env.id)
    if draft is None:
        raise _error(maps.MapError("NO_DRAFT", "Start a draft first"))
    return APIResponse(success=True, data=await draft_read(session, product, env, draft))


@router.put("/{product}/{environment}/draft", response_model=APIResponse[DraftRead])
async def write_draft(
    product: ProductKey,
    environment: EnvironmentKey,
    body: DraftWrite,
    session: Session,
    user: Admin,
) -> APIResponse[DraftRead]:
    """Replace the draft's components and links, as the editor holds them. `revision` must be
    the draft's current one."""
    env = await _environment(session, product, environment)
    try:
        draft = await maps.write_draft(session, env, body.document, body.revision, user.email)
    except maps.MapError as exc:
        raise _error(exc) from exc
    except DocumentError as exc:
        raise AppError(
            status_code=HTTP_422,
            code="MAP_INVALID",
            message="The map can't be stored as it is",
            details={"problems": exc.problems},
        ) from exc
    await session.commit()
    return APIResponse(success=True, data=await draft_read(session, product, env, draft))


@router.put(
    "/{product}/{environment}/draft/components/{component_id}/secrets/{field}",
    response_model=APIResponse[DraftRead],
)
async def set_secret(
    product: ProductKey,
    environment: EnvironmentKey,
    component_id: ComponentId,
    field: FieldKey,
    body: SecretWrite,
    session: Session,
    user: Admin,
    box: Box,
) -> APIResponse[DraftRead]:
    """Set one secret setting. It is sealed at once and never shown again."""
    env = await _environment(session, product, environment)
    try:
        draft = await maps.write_secret(
            session, env, component_id, field, body.value, user.email, box
        )
    except maps.MapError as exc:
        raise _error(exc) from exc
    await session.commit()
    return APIResponse(success=True, data=await draft_read(session, product, env, draft))


@router.delete(
    "/{product}/{environment}/draft/components/{component_id}/secrets/{field}",
    response_model=APIResponse[DraftRead],
)
async def clear_secret(
    product: ProductKey,
    environment: EnvironmentKey,
    component_id: ComponentId,
    field: FieldKey,
    session: Session,
    user: Admin,
    box: Box,
) -> APIResponse[DraftRead]:
    env = await _environment(session, product, environment)
    try:
        draft = await maps.write_secret(session, env, component_id, field, None, user.email, box)
    except maps.MapError as exc:
        raise _error(exc) from exc
    await session.commit()
    return APIResponse(success=True, data=await draft_read(session, product, env, draft))


@router.post(
    "/{product}/{environment}/draft/components/{component_id}:test",
    response_model=APIResponse[TestOutcome],
)
async def test_component(
    product: ProductKey,
    environment: EnvironmentKey,
    component_id: ComponentId,
    session: Session,
    _: FreshAdmin,
    box: Box,
    tester: Tester,
) -> APIResponse[TestOutcome]:
    """Test one component's connection with its draft settings. The result counts for Save
    until the component is changed again."""
    env = await _environment(session, product, environment)
    try:
        await maps.run_test(session, env, component_id, box, tester)
    except maps.MapError as exc:
        raise _error(exc) from exc
    await session.commit()
    draft = await maps.draft_of(session, env.id)
    if draft is None:
        raise RuntimeError("the draft map just saved could not be read back")
    view = await draft_read(session, product, env, draft)
    tested = next(c for c in view.components if c.id == component_id).test
    if tested is None:
        raise RuntimeError("the component just tested has no test result")
    return APIResponse(success=True, data=TestOutcome(test=tested, draft=view))


@router.post("/{product}/{environment}/draft:save", response_model=APIResponse[MapRead])
async def save_draft(
    product: ProductKey,
    environment: EnvironmentKey,
    body: SaveIn,
    session: Session,
    user: FreshAdmin,
) -> APIResponse[MapRead]:
    """Make the draft the live map, as the next version. Refused, with every reason, until each
    added or changed connection has passed its test and nothing required is missing."""
    env = await _environment(session, product, environment)
    try:
        await maps.save(session, env, body.reason, user.email, label=f"{product}/{environment}")
    except maps.MapError as exc:
        raise _error(exc) from exc
    await session.commit()
    return APIResponse(success=True, data=await _map_read(session, product, env))


@router.delete("/{product}/{environment}/draft", response_model=APIResponse[MapRead])
async def discard_draft(
    product: ProductKey, environment: EnvironmentKey, session: Session, _: Admin
) -> APIResponse[MapRead]:
    """Throw the draft away; the saved map stays as it is."""
    env = await _environment(session, product, environment)
    try:
        await maps.discard(session, env)
    except maps.MapError as exc:
        raise _error(exc) from exc
    await session.commit()
    return APIResponse(success=True, data=await _map_read(session, product, env))
