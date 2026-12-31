"""Intake: store a submitted work item once, then decide whether to accept it."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm.exc import StaleDataError

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import EventType, RejectionReason, StepKind, WorkItemStatus
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.clients.base import ClientAdapter, ClientUnavailable
from aegis_sdlc.models.tables import Repository, WorkItem
from aegis_sdlc.repositories import clients as clients_repo
from aegis_sdlc.repositories import work_items as work_items_repo
from aegis_sdlc.schemas.work_items import WorkItemRequest
from aegis_sdlc.services import outbox, step_log

# One fixed key serialises the limit checks, so two items cannot both take the last slot.
# Arbitrary but different from the step-log chain lock.
_INTAKE_LOCK_KEY = 7_262_024_002
_STAGE = "intake"


@dataclass(frozen=True)
class SubmitResult:
    """Outcome of `submit`: the stored item, and whether this call created it."""

    item: WorkItem
    created: bool


@dataclass(frozen=True)
class _Approval:
    """The result of asking the client; `reason` is None when the approval is recorded."""

    reason: RejectionReason | None
    detail: str


@dataclass(frozen=True)
class _Verdict:
    reason: RejectionReason | None
    detail: str
    repository: Repository | None


def request_hash(request: WorkItemRequest) -> str:
    """Return the hex SHA-256 of the request's canonical JSON."""
    body = request.model_dump(mode="json")
    if body.get("environment") is None:
        body.pop("environment", None)  # a request without one hashes as it did before the field existed
    canonical = step_log.canonical_json(body)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _approval_used() -> AppError:
    return AppError(
        status_code=409,
        code="approval_already_used",
        message="This approval already started a work item; a new work item needs a new approval",
    )


async def submit(
    session: AsyncSession, *, client_id: str, idempotency_key: str, request: WorkItemRequest
) -> SubmitResult:
    """Store a work item as `RECEIVED`, once per client and idempotency key.

    The caller commits and then enqueues `intake.check` for a newly created item.

    Raises:
        AppError: 409 `idempotency_conflict` if the key was used with a different request; 409
            `approval_already_used` if the approval already started another work item (one approval, one item).
    """
    digest = request_hash(request)
    existing = await work_items_repo.get_by_idempotency_key(session, client_id, idempotency_key)
    if existing is None:
        if await work_items_repo.approval_is_used(session, client_id, request.approval_id):
            raise _approval_used()
        item = WorkItem(
            client_id=client_id,
            idempotency_key=idempotency_key,
            request_hash=digest,
            incident_id=request.incident_id,
            diagnosis_id=request.diagnosis_id,
            plan_id=request.plan_id,
            approval_id=request.approval_id,
            approver=request.approver,
            requester=request.requester,
            repo_full_name=f"{request.repository.owner}/{request.repository.name}",
            repo_host=request.repository.host,
            environment=request.environment,
            base_branch=request.base_branch,
            acceptance_check=request.acceptance_check,
            status=WorkItemStatus.RECEIVED.value,
            round=0,
        )
        try:
            # a savepoint, so losing a race on the unique key leaves the transaction usable
            async with session.begin_nested():
                session.add(item)
                await session.flush()
        except IntegrityError:
            existing = await work_items_repo.get_by_idempotency_key(session, client_id, idempotency_key)
            if existing is None:
                if await work_items_repo.approval_is_used(session, client_id, request.approval_id):
                    raise _approval_used() from None  # lost a race for the approval to another request
                raise
        else:
            await _log(session, item, decision="received", rationale="stored a signed request", output={})
            return SubmitResult(item, created=True)
    if existing.request_hash != digest:
        raise AppError(
            status_code=409,
            code="idempotency_conflict",
            message="This Idempotency-Key was already used with a different request",
        )
    return SubmitResult(existing, created=False)


async def run_checks(
    factory: async_sessionmaker[AsyncSession],
    *,
    work_item_id: uuid.UUID,
    adapter: ClientAdapter,
    settings: Settings,
    final_attempt: bool = False,
    now: datetime | None = None,
) -> str | None:
    """Run the intake checks for one item and accept or reject it.

    The client is asked first, outside any lock. Then one transaction runs the four-eyes,
    repository and limit checks, writes the status change, the step-log entry and the outbox row,
    and queues an accepted item for Pre QA (`next_status`; the caller dispatches
    `orchestrator.admit`). The transaction holds an advisory lock from the limit checks until it
    ends, so concurrent checks count one at a time. A failed cheap check wins over the approval result.
    An item that is no longer `RECEIVED` is skipped, which makes the task safe to run twice.

    Args:
        factory: Session factory (the function owns its transaction).
        work_item_id: Item to check.
        adapter: The client's adapter, for the approval check.
        settings: Limits.
        final_attempt: True on the last retry; an unreachable client then rejects the item.
        now: Current time; defaults to the system clock.

    Returns:
        The id of the event to deliver once this returns, or None if the item was skipped.

    Raises:
        ClientUnavailable: If the client could not be reached and this is not the final attempt.
            Nothing is written.
    """
    moment = now or datetime.now(UTC)
    async with factory() as session:
        item = await work_items_repo.get(session, work_item_id)
    if item is None or item.status != WorkItemStatus.RECEIVED.value:
        return None
    # the network call happens before the lock, so a slow client never holds up other intakes
    approval = await _check_approval(adapter, item, final_attempt)
    try:
        async with factory() as session, session.begin():
            await session.execute(sa.select(sa.func.pg_advisory_xact_lock(_INTAKE_LOCK_KEY)))
            item = await work_items_repo.get(session, work_item_id)
            if item is None or item.status != WorkItemStatus.RECEIVED.value:
                return None
            verdict = await _evaluate(session, item, approval, settings, moment)
            return await _apply(session, item, verdict, moment)
    except StaleDataError:
        # someone else changed the item (for example a cancel) between our read and write; theirs wins
        return None


async def _check_approval(adapter: ClientAdapter, item: WorkItem, final_attempt: bool) -> _Approval:
    try:
        approval = await adapter.approval_recorded(item)
    except ClientUnavailable as exc:
        if not final_attempt:
            raise
        return _Approval(RejectionReason.APPROVAL_UNVERIFIABLE, str(exc))
    if not approval.recorded:
        reason = (
            RejectionReason.APPROVAL_MISMATCH if approval.mismatch else RejectionReason.APPROVAL_NOT_RECORDED
        )
        return _Approval(reason, approval.detail)
    return _Approval(None, approval.detail)


async def _evaluate(
    session: AsyncSession, item: WorkItem, approval: _Approval, settings: Settings, now: datetime
) -> _Verdict:
    if item.approver.strip().casefold() == item.requester.strip().casefold():
        return _Verdict(
            RejectionReason.APPROVER_IS_REQUESTER, "approver and requester are the same person", None
        )

    # the owner may hold `/` (GitLab subgroups, Azure `organization/project`): the name is the last part
    owner, _, name = item.repo_full_name.rpartition("/")
    repository = await clients_repo.find_allowed_repository(
        session, client_id=item.client_id, host="github", owner=owner, name=name
    )
    if repository is None:
        return _Verdict(RejectionReason.REPOSITORY_NOT_ALLOWED, f"{item.repo_full_name} is not allowed", None)
    if item.repo_host is not None and item.repo_host != repository.provider:
        # the request named another code host than the one the operator registered the repository on
        return _Verdict(
            RejectionReason.REPOSITORY_NOT_ALLOWED,
            f"{item.repo_full_name} is registered on {repository.provider}, not {item.repo_host}",
            None,
        )

    day_start = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    # one client cannot use up the others' day: its own limit first, then the service's ceiling over every client
    per_client = settings.daily_work_item_limit_per_client
    if await work_items_repo.count_accepted_since(session, day_start, item.client_id) >= per_client:
        return _Verdict(
            RejectionReason.DAILY_LIMIT_REACHED,
            f"{per_client} items already today from client {item.client_id}",
            repository,
        )
    if await work_items_repo.count_accepted_since(session, day_start) >= settings.daily_work_item_limit:
        return _Verdict(
            RejectionReason.DAILY_LIMIT_REACHED,
            f"{settings.daily_work_item_limit} items already today",
            repository,
        )
    if (
        await work_items_repo.count_open_for_repository(session, repository.id)
        >= settings.open_prs_per_repo_limit
    ):
        return _Verdict(
            RejectionReason.OPEN_PR_LIMIT_REACHED,
            f"{settings.open_prs_per_repo_limit} items already open in {item.repo_full_name}",
            repository,
        )
    # the cheap checks above win over the approval result, as the contract's order says
    return _Verdict(approval.reason, approval.detail, repository)


async def _apply(session: AsyncSession, item: WorkItem, verdict: _Verdict, now: datetime) -> str:
    data: dict[str, JsonValue]
    if verdict.repository is not None:
        item.repository_id = verdict.repository.id
    if verdict.reason is None:
        item.status = WorkItemStatus.ACCEPTED.value
        # the orchestrator takes over: `admit` moves it to PRE_QA when a slot is free
        item.next_status = WorkItemStatus.PRE_QA.value
        item.queued_at = now
        event_type, data = EventType.ACCEPTED, {}
        decision, rationale = "accepted", verdict.detail
        output: dict[str, JsonValue] = {"status": item.status, "next_status": item.next_status}
    else:
        item.status = WorkItemStatus.REJECTED.value
        item.reason = verdict.reason.value
        item.reason_detail = verdict.detail
        event_type = EventType.REJECTED
        data = {"reason": verdict.reason.value, "detail": verdict.detail}
        decision, rationale = f"rejected: {verdict.reason.value}", verdict.detail
        output = {"status": item.status, "reason": verdict.reason.value}
    await session.flush()
    await _log(session, item, decision=decision, rationale=rationale, output=output, at=now)
    event = await outbox.emit(session, item, event_type, data, now=now)
    return event.event_id


async def _log(
    session: AsyncSession,
    item: WorkItem,
    *,
    decision: str,
    rationale: str,
    output: dict[str, JsonValue],
    at: datetime | None = None,
) -> None:
    await step_log.append(
        session,
        work_item_id=item.id,
        stage=_STAGE,
        round=item.round,
        kind=StepKind.DECISION,
        input={
            "incident_id": item.incident_id,
            "approval_id": item.approval_id,
            "repository": item.repo_full_name,
        },
        rationale=rationale,
        decision=decision,
        output=output,
        at=at,
    )
