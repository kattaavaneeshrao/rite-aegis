"""What a client may do to its work items: answer, cancel, ask for changes, confirm an environment fix, revert a merge.

Each function validates the state under the item's row lock, applies the signal in the caller's
transaction and returns what to dispatch after the commit, so a success always means "recorded".
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import TERMINAL_STATUSES, EventType, StepKind, WorkItemStatus
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.code_hosts.github_api import GitHubError
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import CodeHosts, split_full_name
from aegis_sdlc.models.tables import Repository, WorkItem
from aegis_sdlc.pipeline import service
from aegis_sdlc.pipeline.outcomes import Answer, Cancel, ChangesRequested, EnvironmentResolved, Signal
from aegis_sdlc.pipeline.service import Effects
from aegis_sdlc.repositories import events as events_repo
from aegis_sdlc.repositories import inbox
from aegis_sdlc.repositories import questions as questions_repo
from aegis_sdlc.repositories import work_items as work_items_repo
from aegis_sdlc.services import outbox, step_log
from aegis_sdlc.services.sub_ledger import consolidate_safely


@dataclass(frozen=True)
class ActionResult:
    """The item after the action, and the tasks to dispatch once the caller has committed."""

    item: WorkItem
    effects: Effects
    # False when there was nothing to do (cancelling an item that is already cancelled)
    applied: bool = True


def _conflict(code: str, message: str) -> AppError:
    return AppError(status_code=409, code=code, message=message)


async def _lock(session: AsyncSession, client_id: str, work_item_id: uuid.UUID) -> WorkItem:
    """Lock the client's own item; another client's item is `not_found`, as if it did not exist."""
    owned = await work_items_repo.get_for_client(session, client_id, work_item_id)
    item = await work_items_repo.get_locked(session, work_item_id) if owned is not None else None
    if item is None:
        raise AppError(status_code=404, code="not_found", message="Work item not found")
    return item


async def _allowed_repository(session: AsyncSession, item: WorkItem) -> Repository:
    """The item's repository, while it is still allowed (an operator or the client may have removed it since).

    Raises:
        AppError: 409 `repository_not_allowed`.
    """
    repository = await session.get(Repository, item.repository_id) if item.repository_id else None
    if repository is None or not repository.allowed:
        raise _conflict(
            "repository_not_allowed",
            f"{item.repo_full_name} is no longer allowed: nothing new is started on it",
        )
    return repository


async def _apply(
    session: AsyncSession, item: WorkItem, signal: Signal, settings: Settings, now: datetime | None
) -> ActionResult:
    effects = await service.apply_signal(session, item.id, signal, settings=settings, now=now)
    return ActionResult(item, effects)


async def answer_question(
    session: AsyncSession,
    *,
    client_id: str,
    work_item_id: uuid.UUID,
    question_id: uuid.UUID,
    answer: str,
    answered_by: str,
    settings: Settings,
    now: datetime | None = None,
) -> ActionResult:
    """Record the answer to the item's open question; the item resumes the stage that asked.

    Raises:
        AppError: 404 `not_found`; 409 `no_open_question` if the item is not waiting for an
            answer (including a second answer to the same question); 409 `question_mismatch` if
            `question_id` is not the open one.
    """
    item = await _lock(session, client_id, work_item_id)
    question = await questions_repo.open_for_item(session, item.id)
    if item.status != WorkItemStatus.NEEDS_INFO.value or question is None:
        raise _conflict("no_open_question", "The work item has no open question")
    if question.id != question_id:
        raise _conflict("question_mismatch", "That is not the open question of this work item")
    signal = Answer(question_id=str(question_id), text=answer, answered_by=answered_by)
    return await _apply(session, item, signal, settings, now)


async def cancel(
    session: AsyncSession,
    *,
    client_id: str,
    work_item_id: uuid.UUID,
    by: str,
    reason: str,
    settings: Settings,
    now: datetime | None = None,
) -> ActionResult:
    """Cancel the item. Cancelling an already cancelled item changes nothing (`applied` is False).

    Raises:
        AppError: 404 `not_found`; 409 `already_finished` if the item ended another way.
    """
    item = await _lock(session, client_id, work_item_id)
    if item.status == WorkItemStatus.CANCELLED.value:
        return ActionResult(item, Effects(), applied=False)
    if WorkItemStatus(item.status) in TERMINAL_STATUSES:
        raise _conflict("already_finished", f"The work item already ended as {item.status}")
    return await _apply(session, item, Cancel(by=by, reason=reason), settings, now)


async def request_changes(
    session: AsyncSession,
    *,
    client_id: str,
    work_item_id: uuid.UUID,
    by: str,
    comments: list[str],
    settings: Settings,
    now: datetime | None = None,
) -> ActionResult:
    """Send a `DONE` item back to coding with the reviewer's comments.

    Raises:
        AppError: 404 `not_found`; 409 `not_done` unless the item is `DONE` and not already
            sent back; 409 `repository_not_allowed` when its repository is no longer allowed.
    """
    item = await _lock(session, client_id, work_item_id)
    if item.status != WorkItemStatus.DONE.value or item.next_status is not None:
        raise _conflict("not_done", "Changes can only be requested on a work item that is DONE")
    # the change request is kept for the item's graph: one already waiting for the Supervisor counts as sent back
    if await inbox.change_request_waiting(session, item.id):
        raise _conflict("not_done", "Changes were already requested on this work item")
    await _allowed_repository(session, item)
    return await _apply(session, item, ChangesRequested(by=by, comments=comments), settings, now)


async def environment_resolved(
    session: AsyncSession,
    *,
    client_id: str,
    work_item_id: uuid.UUID,
    by: str,
    note: str,
    settings: Settings,
    now: datetime | None = None,
) -> ActionResult:
    """Confirm the environment problem of the item is fixed; the item is closed.

    Raises:
        AppError: 404 `not_found`; 409 `not_environment_issue` unless the item is `ENVIRONMENT_ISSUE`.
    """
    item = await _lock(session, client_id, work_item_id)
    if item.status != WorkItemStatus.ENVIRONMENT_ISSUE.value:
        raise _conflict(
            "not_environment_issue", "Only a work item waiting on its environment can be resolved"
        )
    return await _apply(session, item, EnvironmentResolved(by=by, note=note), settings, now)


# The statuses in which the pull request is merged; `FAILED` counts only when a `merged` event exists.
_MERGED_STATUSES = frozenset(
    {
        WorkItemStatus.MERGED,
        WorkItemStatus.DEPLOYING,
        WorkItemStatus.POST_QA,
        WorkItemStatus.RESOLVED,
    }
)


async def _is_merged(session: AsyncSession, item: WorkItem) -> bool:
    status = WorkItemStatus(item.status)
    if status in _MERGED_STATUSES:
        return True
    return status == WorkItemStatus.FAILED and await events_repo.has_type(session, item.id, EventType.MERGED)


async def revert_merge(
    session: AsyncSession,
    *,
    client_id: str,
    work_item_id: uuid.UUID,
    by: str,
    reason: str,
    hosts: CodeHosts,
    now: datetime | None = None,
) -> ActionResult:
    """Open a pull request on the code host that reverts the item's merged fix; a person merges it there.

    The item's status does not change. The revert is kept in `summary.revert` and announced with `revert_opened`.

    Raises:
        AppError: 404 `not_found`; 409 `not_merged` unless the item is `MERGED`, `DEPLOYING`, `POST_QA`, `RESOLVED`
            or `FAILED` after a merge; 409 `revert_already_opened`; 409 `repository_not_allowed`; 422 `revert_not_supported` (and the other
            refusals of the host, such as `provider_not_configured`); 502 `code_host_error`.
    """
    moment = now or datetime.now(UTC)
    item = await _lock(session, client_id, work_item_id)
    if item.pr_number is None or not await _is_merged(session, item):
        raise _conflict("not_merged", "Only a work item whose pull request was merged can be reverted")
    if isinstance((item.summary or {}).get("revert"), dict):
        raise _conflict("revert_already_opened", "A revert pull request is already open for this work item")
    repository = await _allowed_repository(session, item)
    provider, host_url = repository.provider, repository.host_url
    try:
        owner, name = split_full_name(provider, item.repo_full_name)
        host = hosts.code_host(provider, host_url)
        if host is None:
            raise PublishRefused("provider_not_configured", f"the {provider} code host is not configured")
        pull = await host.revert_pull(
            owner,
            name,
            item.pr_number,
            title=f"Revert: Aegis fix for incident {item.incident_id} (#{item.pr_number})",
            body=_revert_body(item, by, reason),
            draft=False,
        )
    except PublishRefused as exc:
        raise AppError(status_code=422, code=exc.reason, message=exc.detail or exc.reason) from None
    except GitHubError as exc:
        raise AppError(
            status_code=502, code="code_host_error", message=f"The code host failed ({exc.status})"
        ) from None
    revert: dict[str, JsonValue] = {
        "pr_url": pull.url,
        "pr_number": pull.number,
        "by": by,
        "reason": reason,
        "opened_at": moment.isoformat(),
    }
    item.summary = {**(item.summary or {}), "revert": revert}
    await session.flush()
    await step_log.append(
        session,
        work_item_id=item.id,
        stage="orchestrator",
        round=item.round,
        kind=StepKind.DECISION,
        input={"trigger": "revert", "status": item.status, "pr_number": item.pr_number, "by": by},
        rationale=f"a person asked to revert the merged fix: {reason[:500]}",
        decision="revert_opened",
        output={"revert_pr_url": pull.url, "revert_pr_number": pull.number, "status": item.status},
        at=moment,
    )
    event = await outbox.emit(
        session,
        item,
        EventType.REVERT_OPENED,
        {"pr_url": pull.url, "pr_number": pull.number},
        now=moment,
    )
    await consolidate_safely(session, item.client_id, item.incident_id)
    return ActionResult(item, Effects(event_ids=[event.event_id]))


def _revert_body(item: WorkItem, by: str, reason: str) -> str:
    return (
        f"Reverts the Aegis fix in #{item.pr_number} for incident `{item.incident_id}`.\n\n"
        f"Requested by {by}: {reason}\n\n"
        "Review the change, and merge it on the code host if the revert is right."
    )
