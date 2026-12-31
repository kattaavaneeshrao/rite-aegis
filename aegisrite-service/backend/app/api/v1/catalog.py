"""The rule and action catalogs (BR-GOV-07, BR-GOV-10; story A-03), and each application's log
mapping and freshness schedule (story A-04).

Everyone signed in reads them. An Admin imports an application's pack file into them, and adds
or changes its rules and actions, each with a recent sign-in and a reason, audited. After an
import the database is the source of truth: nothing loads from files by itself.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.gateway import LLMGateway
from app.ai.models import model_gateways
from app.api.deps import get_current_user, get_db, require_any_role
from app.api.v1.knowledge_docs import Kb
from app.api.v1.maps import Box
from app.core.errors import HTTP_422, AppError
from app.detection.activities import agent_paused
from app.knowledge.admin import KnowledgeAdmin, KnowledgeAdminError, fault_of_rule
from app.models.log_settings import FreshnessSchedule, LogMapping
from app.models.product import Product
from app.repositories.catalog_repo import CatalogRepository
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.schemas.catalog import (
    ActionRead,
    ActionWrite,
    LogMappingSuggestIn,
    LogMappingSuggestion,
    LogSettingRead,
    LogSettingWrite,
    PackImport,
    PackImported,
    RuleRead,
    RuleSaved,
    RuleWrite,
)
from app.schemas.common import APIResponse
from app.services.catalog_edit import save_action, save_rule
from app.services.log_mapping_suggest import environment_loki, sample, suggest
from app.services.log_settings import LogSettingsError, save_freshness, save_mapping, stored
from app.services.packs import PackError, import_pack, read_pack_file
from app.settings.sources import LokiSource
from app.signals.mapping_suggest import SampleLine

logger = logging.getLogger(__name__)
router = APIRouter(tags=["catalog"], dependencies=[Depends(get_current_user)])

# The model that drafts what code can't find in a log mapping: the Assistant's, as for the map.
MAPPING_AGENT = "assistant"

Session = Annotated[AsyncSession, Depends(get_db)]
Admin = Annotated[CurrentUser, Depends(require_any_role("Admin"))]
FreshAdmin = Annotated[CurrentUser, Depends(require_any_role("Admin", fresh=True))]
Sampler = Callable[[LokiSource], Awaitable[list[SampleLine]]]


async def get_mapping_gateway() -> LLMGateway:
    """The model an Admin linked to the Assistant agent; tests replace it."""
    return await model_gateways().for_agent(MAPPING_AGENT)


def get_loki_sampler() -> Sampler:
    """Reads the sample from an environment's Loki; tests replace it."""
    return sample


ProductKey = Annotated[str, Path(pattern=r"^[A-Za-z][A-Za-z0-9_]{1,31}$")]
Code = Annotated[str, Path(min_length=2, max_length=16)]


@router.get("/rules", response_model=APIResponse[list[RuleRead]], status_code=status.HTTP_200_OK)
async def list_rules(
    session: Session,
    product: str | None = Query(default=None, description="Product key, e.g. RITESYNC"),
) -> APIResponse[list[RuleRead]]:
    """The rule catalog (BR-GOV-07)."""
    rules = await CatalogRepository(session).list_rules(product.upper() if product else None)
    return APIResponse(success=True, data=[RuleRead.model_validate(rule) for rule in rules])


@router.get(
    "/actions", response_model=APIResponse[list[ActionRead]], status_code=status.HTTP_200_OK
)
async def list_actions(
    session: Session,
    product: str | None = Query(default=None, description="Product key, e.g. RITESYNC"),
) -> APIResponse[list[ActionRead]]:
    """The action catalog (BR-GOV-10). Which may run is the allow-list under Governance."""
    actions = await CatalogRepository(session).list_actions(product.upper() if product else None)
    return APIResponse(success=True, data=[ActionRead.model_validate(a) for a in actions])


@router.post("/products/{product}/pack:import", response_model=APIResponse[PackImported])
async def import_pack_file(
    product: ProductKey, body: PackImport, session: Session, kb: Kb, user: FreshAdmin
) -> APIResponse[PackImported]:
    """Import a pack file (aegis-pack/1), whatever its file name and whichever application it
    was written for, into this application's catalogs: its rules and actions are added or
    updated by code; nothing is disabled. `dry_run` only says what would change.
    Its fault documents then go to the knowledge base, for the agents to find; `knowledge` says
    whether they did."""
    try:
        pack = read_pack_file(body.pack)
        changes = await import_pack(
            session, product, pack, actor=AuditActor.user(user.email), reason=body.reason
        )
    except PackError as exc:
        await session.rollback()
        raise AppError(
            status_code=HTTP_422,
            code="PACK_INVALID",
            message=str(exc),
        ) from exc
    knowledge = None
    if body.dry_run:
        await session.rollback()
    else:
        product_id = await session.scalar(select(Product.id).where(Product.key == product))
        await session.commit()
        if product_id is not None and pack.faults:
            knowledge = await _send_faults(kb, product_id, pack.faults)
    return APIResponse(
        success=True,
        data=PackImported(
            product=product,
            written_for=pack.product,
            version=pack.version,
            changes=changes,
            dry_run=body.dry_run,
            knowledge=knowledge,
        ),
    )


async def _send_faults(kb: KnowledgeAdmin, product_id: Any, faults: list[dict[str, Any]]) -> str:
    """Best effort: the catalog is saved either way; the answer says if kb didn't get them."""
    try:
        sent = await kb.push_faults(product_id, faults)
    except KnowledgeAdminError as exc:
        logger.warning("Fault documents not sent to the knowledge base: %s", exc)
        return f"Not sent to the knowledge base: {exc}. Import again, or save the rule, later."
    return f"{sent} fault document{'s' if sent != 1 else ''} sent to the knowledge base"


@router.put("/products/{product}/rules/{code}", response_model=APIResponse[RuleSaved])
async def put_rule(
    product: ProductKey, code: Code, body: RuleWrite, session: Session, kb: Kb, user: FreshAdmin
) -> APIResponse[RuleSaved]:
    """Add or change one of the application's rules. The pre-filter picks it up within
    SIGNALS_RULES_REFRESH_SECONDS; its fault document goes to the knowledge base."""
    rule = await save_rule(session, product, code.upper(), body, actor=AuditActor.user(user.email))
    await session.commit()
    knowledge = await _send_faults(kb, rule.product_id, [fault_of_rule(rule)])
    return APIResponse(
        success=True, data=RuleSaved(rule=RuleRead.model_validate(rule), knowledge=knowledge)
    )


@router.put("/products/{product}/actions/{code}", response_model=APIResponse[ActionRead])
async def put_action(
    product: ProductKey, code: Code, body: ActionWrite, session: Session, user: FreshAdmin
) -> APIResponse[ActionRead]:
    """Add or change one of the application's actions."""
    action = await save_action(
        session, product, code.upper(), body, actor=AuditActor.user(user.email)
    )
    await session.commit()
    return APIResponse(success=True, data=ActionRead.model_validate(action))


# --- Log mapping and freshness schedule (story A-04) ---


def _setting_read(product: str, row: LogMapping | FreshnessSchedule | None) -> LogSettingRead:
    if row is None:
        return LogSettingRead(product=product, body=None)
    return LogSettingRead(
        product=product,
        body=row.body,
        revision=row.revision,
        updated_by=row.updated_by,
        updated_at=row.updated_at,
    )


def _setting_error(exc: LogSettingsError) -> AppError:
    return AppError(status_code=HTTP_422, code="SETTING_INVALID", message=str(exc))


@router.get("/products/{product}/log-mapping", response_model=APIResponse[LogSettingRead])
async def get_log_mapping(product: ProductKey, session: Session) -> APIResponse[LogSettingRead]:
    """Where the application's log lines get their level, component, entity and request id,
    and which attributes are kept for rules to match on. Until one is set its logs aren't read."""
    key = product.upper()
    return APIResponse(
        success=True, data=_setting_read(key, await stored(session, LogMapping, key))
    )


@router.put("/products/{product}/log-mapping", response_model=APIResponse[LogSettingRead])
async def put_log_mapping(
    product: ProductKey, body: LogSettingWrite, session: Session, user: FreshAdmin
) -> APIResponse[LogSettingRead]:
    """Set the application's log mapping. The signals service rebuilds with it within
    SIGNALS_SOURCES_REFRESH_SECONDS."""
    try:
        row, _ = await save_mapping(
            session, product, body.body, actor=AuditActor.user(user.email), reason=body.reason
        )
    except LogSettingsError as exc:
        raise _setting_error(exc) from exc
    await session.commit()
    return APIResponse(success=True, data=_setting_read(product.upper(), row))


@router.post(
    "/products/{product}/log-mapping:suggest", response_model=APIResponse[LogMappingSuggestion]
)
async def suggest_log_mapping(
    product: ProductKey,
    body: LogMappingSuggestIn,
    session: Session,
    box: Box,
    sampler: Annotated[Sampler, Depends(get_loki_sampler)],
    llm: Annotated[LLMGateway, Depends(get_mapping_gateway)],
    user: Admin,
) -> APIResponse[LogMappingSuggestion]:
    """Draft a log mapping from a sample of the environment's own lines, read from the Loki on
    its saved System Map. Code drafts it; the model is asked only about the fields code left
    thin, unless `use_model` is false or the Assistant is paused there. Nothing is saved: the
    Admin checks the draft and saves it with PUT log-mapping."""
    key, environment = product.upper(), body.environment.upper()
    source = await environment_loki(session, box, key, environment)
    model_off = None
    if not body.use_model:
        model_off = "off"
    elif await agent_paused(session, MAPPING_AGENT, key, environment):
        model_off = "paused"
    # The sample and the model can take a while: give the connection back first.
    await session.rollback()
    lines = await sampler(source)
    suggestion = await suggest(lines, key, environment, llm=llm, model_off=model_off)
    return APIResponse(success=True, data=LogMappingSuggestion.model_validate(asdict(suggestion)))


@router.get("/products/{product}/freshness", response_model=APIResponse[LogSettingRead])
async def get_freshness(product: ProductKey, session: Session) -> APIResponse[LogSettingRead]:
    """The tables the application loads on a schedule: how often, with how much grace, and the
    event that marks a finished load."""
    key = product.upper()
    row = await stored(session, FreshnessSchedule, key)
    return APIResponse(success=True, data=_setting_read(key, row))


@router.put("/products/{product}/freshness", response_model=APIResponse[LogSettingRead])
async def put_freshness(
    product: ProductKey, body: LogSettingWrite, session: Session, user: FreshAdmin
) -> APIResponse[LogSettingRead]:
    """Set the application's freshness schedule."""
    try:
        row, _ = await save_freshness(
            session, product, body.body, actor=AuditActor.user(user.email), reason=body.reason
        )
    except LogSettingsError as exc:
        raise _setting_error(exc) from exc
    await session.commit()
    return APIResponse(success=True, data=_setting_read(product.upper(), row))
