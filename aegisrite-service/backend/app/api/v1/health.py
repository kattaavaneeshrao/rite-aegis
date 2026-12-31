"""The console's System Health page (console plan C2 to C5, C7). Read-only for any signed-in role,
except asking for a new commentary and muting an error pattern (Admin or Operator).

Every route names one product environment, and an unknown one is a 404, never an empty page:
"Aegis doesn't know this environment" is not "nothing is wrong".
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user, get_db, require_any_role
from app.core.config import settings
from app.core.core_client import SYSTEM_TASK_QUEUE
from app.core.errors import HTTP_422, AppError
from app.models.narrative import HealthCommentary
from app.models.product import Environment
from app.models.signal_state import SignalLine, TableFreshness
from app.narratives.types import CommentaryRequest
from app.repositories.product_repo import ProductRepository
from app.schemas.auth import CurrentUser
from app.schemas.common import APIResponse
from app.schemas.health import (
    DatabaseRead,
    FreshnessRead,
    LogLineRead,
    LogLinesRead,
    PatternMutedRead,
    PatternMuteIn,
    PatternRead,
    ProbeRead,
    ServiceRead,
    TableFreshnessRead,
)
from app.schemas.signals import ULID_PATTERN
from app.services.db_health import database_reads
from app.services.error_patterns import PatternKey, PatternNotFoundError, set_muted
from app.services.health_reads import component_services, log_patterns_of, source_of
from app.services.log_settings import read_freshness
from app.services.probe_reads import probe_reads
from app.services.system_health import table_status

router = APIRouter(prefix="/health", tags=["health"])

Session = Annotated[AsyncSession, Depends(get_db)]
SignedIn = Annotated[CurrentUser, Depends(get_current_user)]
Operator = Annotated[CurrentUser, Depends(require_any_role("Admin", "Operator"))]
KEY_PATTERN = r"^[A-Z][A-Z0-9_]{0,31}$"
Product = Annotated[str, Query(pattern=KEY_PATTERN)]
EnvironmentKey = Annotated[str, Query(pattern=KEY_PATTERN)]


async def environment_or_404(session: AsyncSession, product: str, environment: str) -> Environment:
    found = await ProductRepository(session).get_environment(product, environment)
    if found is None:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="ENVIRONMENT_NOT_FOUND",
            message=f"Aegis has no environment {environment} for {product}",
        )
    return found


def _like(text: str) -> str:
    """A LIKE pattern that matches `text` literally."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


@router.get("/logs", response_model=APIResponse[LogLinesRead])
async def recent_lines(
    session: Session,
    _: SignedIn,
    product: Product,
    environment: EnvironmentKey,
    after_id: Annotated[str | None, Query(pattern=ULID_PATTERN)] = None,
    component: Annotated[str | None, Query(max_length=128)] = None,
    level: Literal["debug", "info", "warn", "error", "fatal"] | None = None,
    q: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
    since: datetime | None = None,
    until: datetime | None = None,
    before_id: Annotated[str | None, Query(pattern=ULID_PATTERN)] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> APIResponse[LogLinesRead]:
    """Redacted lines, oldest first, from the last SIGNAL_LINES_RETENTION_HOURS that Aegis keeps.

    - Neither id: the latest `limit` lines.
    - `after_id`: up to `limit` lines newer than it (poll with the returned `next_after_id`).
    - `before_id`: the `limit` lines just older than it (page back with `older_before_id`).

    `since` and `until` keep only lines logged in [since, until), like a time range in Grafana.
    """
    if after_id and before_id:
        raise AppError(
            status_code=HTTP_422,
            code="INVALID_RANGE",
            message="Ask for lines after one line or before one, not both",
        )
    if since and until and since >= until:
        raise AppError(
            status_code=HTTP_422,
            code="INVALID_RANGE",
            message="The start of the time range must be before its end",
        )
    await environment_or_404(session, product, environment)
    stmt = select(SignalLine).where(
        SignalLine.product == product, SignalLine.environment == environment
    )
    if component:
        stmt = stmt.where(SignalLine.component == component)
    if level:
        stmt = stmt.where(SignalLine.level == level)
    if q:
        stmt = stmt.where(SignalLine.text.ilike(_like(q), escape="\\"))
    if since:
        stmt = stmt.where(SignalLine.time >= since)
    if until:
        stmt = stmt.where(SignalLine.time < until)
    # The first page of a time range also says how many lines the whole range holds, so the
    # console can show "5,000 of 6,030". Pages after it (and the live tail) don't count again.
    total: int | None = None
    if (since or until) and not after_id and not before_id:
        total = await session.scalar(select(func.count()).select_from(stmt.subquery()))
    older_before_id: str | None = None
    if after_id:
        stmt = stmt.where(SignalLine.id > after_id).order_by(SignalLine.id).limit(limit)
        rows = list((await session.execute(stmt)).scalars())
    else:
        if before_id:
            stmt = stmt.where(SignalLine.id < before_id)
        stmt = stmt.order_by(SignalLine.id.desc()).limit(limit)
        rows = list(reversed((await session.execute(stmt)).scalars().all()))
        # A full page may have older lines behind it; a short one reached the start.
        older_before_id = rows[0].id if len(rows) == limit else None
    lines = [LogLineRead.model_validate(row) for row in rows]
    next_after_id = lines[-1].id if lines and not before_id else after_id
    return APIResponse(
        success=True,
        data=LogLinesRead(
            lines=lines,
            next_after_id=next_after_id,
            older_before_id=older_before_id,
            total=total,
            kept_hours=settings.signal_lines_retention_hours,
        ),
    )


@router.get("/patterns", response_model=APIResponse[list[PatternRead]])
async def log_patterns(
    session: Session,
    _: SignedIn,
    product: Product,
    environment: EnvironmentKey,
) -> APIResponse[list[PatternRead]]:
    """Warn and error log templates seen in the last 24 hours: new, rising against the 6 days
    before, or the same as usual."""
    await environment_or_404(session, product, environment)
    found = await log_patterns_of(session, product, environment, datetime.now(UTC))
    return APIResponse(success=True, data=[PatternRead.model_validate(p) for p in found[:200]])


async def _mute(
    session: AsyncSession, body: PatternMuteIn, user: CurrentUser, muted: bool
) -> APIResponse[PatternMutedRead]:
    await environment_or_404(session, body.product, body.environment)
    key = PatternKey(body.product, body.environment, body.component, body.template_id)
    try:
        row = await set_muted(
            session, key, muted, actor=user.email, reason=body.reason, now=datetime.now(UTC)
        )
    except PatternNotFoundError as exc:
        raise AppError(
            status_code=status.HTTP_404_NOT_FOUND, code="PATTERN_NOT_FOUND", message=str(exc)
        ) from exc
    await session.commit()
    return APIResponse(
        success=True,
        data=PatternMutedRead(
            component=row.component,
            template_id=row.template_id,
            template=row.template,
            muted=row.muted_at is not None,
        ),
    )


@router.post("/patterns:mute", response_model=APIResponse[PatternMutedRead])
async def mute_pattern(
    body: PatternMuteIn, session: Session, user: Operator
) -> APIResponse[PatternMutedRead]:
    """Mute an error pattern (it is noise): still counted here, never an incident again until
    unmuted. Audited as ERROR_PATTERN_MUTED."""
    return await _mute(session, body, user, True)


@router.post("/patterns:unmute", response_model=APIResponse[PatternMutedRead])
async def unmute_pattern(
    body: PatternMuteIn, session: Session, user: Operator
) -> APIResponse[PatternMutedRead]:
    """Unmute an error pattern: if it is new again it opens an incident. Audited as
    ERROR_PATTERN_UNMUTED."""
    return await _mute(session, body, user, False)


@router.get("/freshness", response_model=APIResponse[FreshnessRead])
async def data_freshness(
    session: Session,
    _: SignedIn,
    product: Product,
    environment: EnvironmentKey,
) -> APIResponse[FreshnessRead]:
    """Each table the application's freshness schedule lists (set in the Catalog), against its
    last finished load. `configured` is false when it lists none."""
    await environment_or_404(session, product, environment)
    config = (await read_freshness(session, [product]))[product]
    loads = await session.execute(
        select(TableFreshness.entity, TableFreshness.last_load_at).where(
            TableFreshness.product == product, TableFreshness.environment == environment
        )
    )
    last = dict(loads.tuples().all())
    now = datetime.now(UTC)
    tables = [
        TableFreshnessRead.model_validate(
            table_status(t.entity, t.every_minutes, t.grace_minutes, last.get(t.entity), now)
        )
        for t in config.tables
    ]
    order = {"overdue": 0, "late": 1, "waiting": 2, "on_time": 3}
    tables.sort(key=lambda t: (order[t.status], t.entity))
    return APIResponse(
        success=True, data=FreshnessRead(configured=bool(config.tables), tables=tables)
    )


@router.get("/services", response_model=APIResponse[list[ServiceRead]])
async def services(
    session: Session,
    _: SignedIn,
    product: Product,
    environment: EnvironmentKey,
) -> APIResponse[list[ServiceRead]]:
    """The environment's log source, and each component that logged in the last day, judged
    from its lines. The components Aegis probes itself are read from /health/probes."""
    await environment_or_404(session, product, environment)
    now = datetime.now(UTC)
    source = await source_of(session, product, environment, now)
    found = [source] if source else []
    found += await component_services(session, product, environment, now)
    return APIResponse(success=True, data=[ServiceRead.model_validate(s) for s in found])


@router.get("/probes", response_model=APIResponse[list[ProbeRead]])
async def probes(
    session: Session,
    _: SignedIn,
    product: Product,
    environment: EnvironmentKey,
) -> APIResponse[list[ProbeRead]]:
    """Each System Map component with an address Aegis probes (story M-07), except databases
    (see /health/databases): whether it answered last time, how fast, the failures in a row
    against the number that opens an incident, and that incident when one is open. `not_checked`
    means no current probe result."""
    found = await environment_or_404(session, product, environment)
    return APIResponse(
        success=True, data=await probe_reads(session, product, found, datetime.now(UTC))
    )


@router.get("/databases", response_model=APIResponse[list[DatabaseRead]])
async def databases(
    session: Session,
    _: SignedIn,
    product: Product,
    environment: EnvironmentKey,
) -> APIResponse[list[DatabaseRead]]:
    """Each database box on the environment's saved System Map: whether it answers, how fast
    against its usual (the median of the last 7 days, once there are 20 samples), its sessions
    against the limit, and its last 120 samples. `deep` is false for an engine checked by its
    port only; `waiting` means no sample yet."""
    found = await environment_or_404(session, product, environment)
    return APIResponse(
        success=True, data=await database_reads(session, product, found, datetime.now(UTC))
    )


# (workflow id, request) -> True when started, False when one for the environment is still running.
CommentaryStarter = Callable[[str, CommentaryRequest], Awaitable[bool]]


async def _start_commentary(workflow_id: str, request: CommentaryRequest) -> bool:
    from temporalio.exceptions import WorkflowAlreadyStartedError

    from app.core.core_client import get_core_client
    from app.workflows.narratives import CommentaryWorkflow

    client = await get_core_client()
    try:
        await client.start_workflow(
            CommentaryWorkflow.run, request, id=workflow_id, task_queue=SYSTEM_TASK_QUEUE
        )
    except WorkflowAlreadyStartedError:
        return False
    return True


def get_commentary_starter() -> CommentaryStarter:
    """Starts a commentary on Core; tests replace it."""
    return _start_commentary


class CommentaryRead(BaseModel):
    """The Assistant agent's latest few sentences on the environment (story C-07)."""

    status: str  # written, unavailable, paused
    text: str | None
    highlights: list[str]
    model: str | None
    reason: str | None
    created_at: datetime


@router.get("/commentary", response_model=APIResponse[CommentaryRead | None])
async def commentary(
    session: Session,
    _: SignedIn,
    product: Product,
    environment: EnvironmentKey,
) -> APIResponse[CommentaryRead | None]:
    """The latest commentary, or null before the first. When the model couldn't write one, it
    says so with the reason, and there is no text."""
    await environment_or_404(session, product, environment)
    row = await session.scalar(
        select(HealthCommentary)
        .where(HealthCommentary.product == product, HealthCommentary.environment == environment)
        .order_by(HealthCommentary.created_at.desc())
        .limit(1)
    )
    found = (
        CommentaryRead(
            status=row.status,
            text=row.text,
            highlights=row.highlights,
            model=row.model,
            reason=row.reason,
            created_at=row.created_at,
        )
        if row
        else None
    )
    return APIResponse(success=True, data=found)


class RefreshStarted(BaseModel):
    workflow_id: str
    # True when the Assistant agent was already writing one for this environment; that one is the
    # answer.
    already_running: bool
    # When the commentary shown now was written: the console waits for one newer than this.
    previous_at: datetime | None


@router.post(
    "/commentary:refresh",
    response_model=APIResponse[RefreshStarted],
    status_code=status.HTTP_202_ACCEPTED,
)
async def refresh_commentary(
    session: Session,
    _: Annotated[CurrentUser, Depends(require_any_role("Admin", "Operator"))],
    product: Product,
    environment: EnvironmentKey,
    start: Annotated[CommentaryStarter, Depends(get_commentary_starter)],
) -> APIResponse[RefreshStarted]:
    """Have the Assistant agent write a new commentary for the environment now, from the facts as
    they are, even when nothing changed since the last. It appears as the latest commentary when
    written (or says why it couldn't). One at a time per environment."""
    await environment_or_404(session, product, environment)
    previous = await session.scalar(
        select(HealthCommentary.created_at)
        .where(HealthCommentary.product == product, HealthCommentary.environment == environment)
        .order_by(HealthCommentary.created_at.desc())
        .limit(1)
    )
    workflow_id = f"commentary-refresh-{product.lower()}-{environment.lower()}"
    try:
        started = await start(
            workflow_id, CommentaryRequest(product=product, environment=environment, force=True)
        )
    except Exception as exc:
        raise AppError(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            code="CORE_UNAVAILABLE",
            message="The Assistant agent could not be reached; try again shortly",
        ) from exc
    return APIResponse(
        success=True,
        data=RefreshStarted(
            workflow_id=workflow_id, already_running=not started, previous_at=previous
        ),
    )
