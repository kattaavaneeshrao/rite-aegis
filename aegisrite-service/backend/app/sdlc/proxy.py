"""What the console reads and does with an incident's code fix (Aegis v2 Phase 6).

The console never holds SDLC credentials. Reads of the work item's steps, questions, diff and
findings are fetched from the SDLC Service with Aegis's signed token and passed through inside
Aegis's envelope, unchanged. What a person does here (answer the agent's question, cancel the
work, ask for changes to the pull request) is sent to the service the same way and recorded on
the incident's timeline and in the audit ledger: the ledger holds a digest of their words, the
timeline the words, redacted.

Failures of the service are Aegis errors the console can show: 502 `SDLC_UNAVAILABLE` (it could
not be reached, or it answered 5xx), 502 `SDLC_AUTH_FAILED` (it did not accept Aegis's token), and
its own refusals under their own codes in capitals (409 `NO_OPEN_QUESTION`,
`QUESTION_MISMATCH`, `ALREADY_FINISHED`, `NOT_DONE`; 422).
"""

import hashlib
import re
import uuid
from typing import Any

from aegis_redaction import Redactor
from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.models.sdlc import (
    ACTIVE_STATUSES,
    DONE,
    ENVIRONMENT_ISSUE,
    MAX_ROUNDS,
    SdlcWatch,
    SdlcWorkItem,
)
from app.repositories.audit_repo import AuditRepository
from app.repositories.incident_event_repo import IncidentTimeline
from app.schemas.audit import AuditActor
from app.schemas.auth import CurrentUser
from app.sdlc.client import SdlcClient, SdlcError, SdlcReply, work_item_path
from app.sdlc.repository import SdlcRepository
from app.sdlc.schemas import CodeFixApprovalRead, CodeFixSummary, OpenQuestionRead, WatchRead

_PR_NUMBER = re.compile(r"/pull/(\d+)(?:/|$)")


def pr_number_of(url: str | None) -> int | None:
    """The pull request's number, read from a GitHub link (`.../pull/42`); None for any other."""
    found = _PR_NUMBER.search(url or "")
    return int(found.group(1)) if found else None


def watch_read(row: SdlcWatch | None) -> WatchRead | None:
    """Oversight's watch as the Code tab shows it."""
    if row is None:
        return None
    return WatchRead(
        status=row.status,  # type: ignore[arg-type]
        started_at=row.started_at,
        watching_until=row.watch_until,
        check_every_seconds=row.check_every_seconds,
        checks_done=row.checks_done,
        last_check_at=row.last_check_at,
        last_check=row.last_check,
        ended_at=row.ended_at,
        error_signature=row.error_signature,
        merge_sha=row.merge_sha,
        pr_url=row.pr_url,
        earlier_reopens=row.earlier_reopens,
        knowledge_written=row.kb_written_at is not None,
        ledger_notified=row.ledger_notified_at is not None,
        last_error=row.last_error,
    )


def summarise(
    item: SdlcWorkItem, work_item_count: int, watch: SdlcWatch | None = None
) -> CodeFixSummary:
    """The work item as the Code tab shows it."""
    question = item.open_question
    return CodeFixSummary(
        incident_id=item.incident_id,
        work_item_id=item.work_item_id,
        status=item.status,
        round=item.round,
        max_rounds=MAX_ROUNDS,
        not_reproduced=item.not_reproduced,
        not_reproduced_reason=item.not_reproduced_reason,
        mr_url=item.mr_url,
        pr_url=item.mr_url,
        pr_number=pr_number_of(item.mr_url),
        approval=CodeFixApprovalRead(
            approval_id=item.approval_id,
            approver=item.approver,
            requester=item.requester,
            reason=item.approval_reason,
            approved_at=item.created_at,
        ),
        repository=item.repository,
        base_branch=item.base_branch,
        open_question=OpenQuestionRead.model_validate(question) if question else None,
        end_reason=item.end_reason,
        end_detail=item.end_detail,
        summary=item.summary,
        attempts=item.attempts,
        last_error=item.last_error,
        next_attempt_at=item.next_attempt_at,
        work_item_count=work_item_count,
        created_at=item.created_at,
        updated_at=item.updated_at,
        watch=watch_read(watch),
        revert_pr_url=item.revert_pr_url,
        revert_pr_number=item.revert_pr_number,
    )


def as_app_error(error: SdlcError) -> AppError:
    """The console-facing error for a failed call to the service."""
    if error.retryable or error.status_code >= 500 or error.code.startswith("sdlc_"):
        return AppError(
            status_code=status.HTTP_502_BAD_GATEWAY,
            code="SDLC_UNAVAILABLE",
            message=f"The SDLC Service did not answer: {error.message}",
        )
    if error.status_code in (401, 403):
        return AppError(
            status_code=status.HTTP_502_BAD_GATEWAY,
            code="SDLC_AUTH_FAILED",
            message=f"The SDLC Service did not accept Aegis's token ({error.code})",
        )
    if error.status_code == 404:
        return AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="CODE_FIX_NOT_FOUND",
            message="The SDLC Service has no such work item (or that part of it)",
        )
    return AppError(
        status_code=error.status_code if error.status_code in (400, 409, 422) else 502,
        code=error.code.upper(),
        message=error.message,
    )


def stored_diff(summary: dict[str, Any] | None) -> str | None:
    """The unified diff of a stored change summary (`summary.result.diff`, from `done` and
    `merged`), or None."""
    result = summary.get("result") if isinstance(summary, dict) else None
    diff = result.get("diff") if isinstance(result, dict) else None
    return diff if isinstance(diff, str) and diff.strip() else None


def step_from_event(position: int, payload: dict[str, Any]) -> dict[str, Any]:
    """A stored `step` event as the Code tab's step entry (the service's `StepResponse` shape;
    there are no prompts or output in it)."""
    raw = payload.get("data")
    data: dict[str, Any] = raw if isinstance(raw, dict) else {}
    tool = data.get("tool")
    return {
        "id": position,
        "stage": str(data.get("stage") or ""),
        "round": int(payload.get("round") or 0),
        "kind": "tool_call" if tool else "decision",
        "input": {"step": data.get("step"), "tool": tool},
        "rationale": str(data.get("summary") or ""),
        "decision": str(data.get("outcome") or ""),
        "output": {},
        "at": payload.get("occurred_at"),
    }


def revert_of(data: Any) -> dict[str, Any]:
    """The revert pull request the service reports in the work item's `summary.revert`
    (`pr_url`, `pr_number`); empty when the answer carries none."""
    summary = data.get("summary") if isinstance(data, dict) else None
    revert = summary.get("revert") if isinstance(summary, dict) else None
    if not isinstance(revert, dict):
        return {}
    url, number = revert.get("pr_url"), revert.get("pr_number")
    found: dict[str, Any] = {}
    if isinstance(url, str) and url:
        found["pr_url"] = url[:2000]
    if isinstance(number, int) and not isinstance(number, bool):
        found["pr_number"] = number
    return found


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class CodeFixProxy:
    def __init__(self, session: AsyncSession, client: SdlcClient) -> None:
        self.session = session
        self.client = client
        self.repo = SdlcRepository(session)

    # --- reads ---

    async def summary(self, incident_id: uuid.UUID) -> CodeFixSummary:
        item = await self._latest(incident_id)
        return await self._summarised(item)

    async def steps(
        self, incident_id: uuid.UUID, *, after: int, limit: int, source: str | None = None
    ) -> Any:
        """The work item's steps, oldest first (a list of the service's `StepResponse` shape).

        `source` `events` is the progress lines the service pushed as `step` events (stored here,
        so it works while the service is busy or down; `id` is the position in that list, so
        `after` skips that many). `service` is the service's own hash-chained step log. Without
        `source`: the stored progress lines when there are any, else the service's log (items
        from before step events, or whose loop has not started).
        """
        item = await self._latest(incident_id)
        if item.work_item_id is None:
            return []
        if source == "events" or (source is None and await self.repo.step_event_count(item.id)):
            events = await self.repo.step_events(item.id, after=after, limit=limit)
            return [step_from_event(after + n, e.payload) for n, e in enumerate(events, start=1)]
        reply = await self._get(
            work_item_path(item.work_item_id, "steps"), {"after": after, "limit": limit}
        )
        return reply.data

    async def questions(self, incident_id: uuid.UUID) -> Any:
        """Every question the agent asked, with its answer (a list)."""
        item = await self._latest(incident_id)
        if item.work_item_id is None:
            return []
        return (await self._get(work_item_path(item.work_item_id, "questions"))).data

    async def diff(self, incident_id: uuid.UUID) -> Any:
        """The change as the service holds it (`GET /v1/work-items/{id}/diff`), or else the
        diff of the change summary Aegis stored from the service's `done` and `merged` events.

        Seen live: the service has no diff route (its contract names none), so every Code tab
        read "Couldn't load the diff" although the reviewed diff had arrived with `done`. The
        stored copy is what was reviewed and published; the service's own answer comes first.
        """
        item = await self._known(await self._latest(incident_id))
        if item.work_item_id is None:
            raise RuntimeError("the code fix has no SDLC work item id")
        try:
            return (await self._get(work_item_path(item.work_item_id, "diff"))).data
        except AppError as exc:
            stored = stored_diff(item.summary)
            if stored is None or exc.status_code not in (404, 502):
                raise
            return {"diff": stored, "source": "stored"}

    async def findings(self, incident_id: uuid.UUID) -> Any:
        """The scanners' and the reviewer's findings: the `findings` of the work item (a list)."""
        item = await self._latest(incident_id)
        if item.work_item_id is None:
            return []
        data = (await self._get(work_item_path(item.work_item_id))).data
        found = data.get("findings") if isinstance(data, dict) else None
        return found if isinstance(found, list) else []

    # --- what a person does ---

    async def answer(
        self, incident_id: uuid.UUID, *, user: CurrentUser, question_id: uuid.UUID, text: str
    ) -> CodeFixSummary:
        item = await self._active(await self._latest(incident_id))
        if item.work_item_id is None:
            raise RuntimeError("the code fix has no SDLC work item id")
        await self._post(
            work_item_path(item.work_item_id, "answers"),
            {"question_id": str(question_id), "answer": text, "answered_by": user.email},
        )
        item = await self._record(
            incident_id,
            "CODE_FIX_ANSWERED",
            user,
            {"question_id": str(question_id), "answer": Redactor().redact_text(text)},
            {"question_id": str(question_id), "answer_digest": _digest(text)},
            reason="Answered the coding agent's question",
            clear_question=True,
        )
        return await self._summarised(item)

    async def cancel(
        self, incident_id: uuid.UUID, *, user: CurrentUser, reason: str
    ) -> CodeFixSummary:
        item = await self._active(await self._latest(incident_id))
        if item.work_item_id is None:
            raise RuntimeError("the code fix has no SDLC work item id")
        await self._post(
            work_item_path(item.work_item_id, "cancel"), {"by": user.email, "reason": reason}
        )
        item = await self._record(
            incident_id,
            "CODE_FIX_CANCEL_REQUESTED",
            user,
            {"reason": reason},
            {"reason": reason},
            reason=reason,
        )
        return await self._summarised(item)

    async def request_changes(
        self, incident_id: uuid.UUID, *, user: CurrentUser, text: str
    ) -> CodeFixSummary:
        item = await self._known(await self._latest(incident_id))
        if item.status != DONE:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="NOT_DONE",
                message="Changes can be asked for once the pull request is ready for review",
                details={"state": item.status},
            )
        if item.work_item_id is None:
            raise RuntimeError("the code fix has no SDLC work item id")
        await self._post(
            work_item_path(item.work_item_id, "changes-requested"),
            {"by": user.email, "comments": [text]},
        )
        item = await self._record(
            incident_id,
            "CODE_FIX_CHANGES_REQUESTED",
            user,
            {"comments": Redactor().redact_text(text)},
            {"comments_digest": _digest(text)},
            reason="Asked the coding agent for changes to the pull request",
        )
        return await self._summarised(item)

    async def environment_resolved(
        self, incident_id: uuid.UUID, *, user: CurrentUser, note: str
    ) -> SdlcWorkItem:
        """A person fixed the environment Pre QA found at fault: the service closes the item.
        409 `NOT_ENVIRONMENT_ISSUE` unless the item waits on its environment."""
        item = await self._known(await self._latest(incident_id))
        if item.status != ENVIRONMENT_ISSUE:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="NOT_ENVIRONMENT_ISSUE",
                message="The code fix is not waiting on its environment",
                details={"state": item.status},
            )
        if item.work_item_id is None:
            raise RuntimeError("the code fix has no SDLC work item id")
        await self._post(
            work_item_path(item.work_item_id, "environment-resolved"),
            {"by": user.email, "note": note},
        )
        return await self._record(
            incident_id,
            "CODE_FIX_ENVIRONMENT_RESOLVED",
            user,
            {"note": Redactor().redact_text(note)},
            {"note_digest": _digest(note)},
            reason="Confirmed the environment problem is fixed",
        )

    async def revert(
        self, incident_id: uuid.UUID, *, user: CurrentUser, reason: str
    ) -> CodeFixSummary:
        """Ask the service to open a pull request that reverts the merged fix (Post QA failed, or
        the fix misbehaves). Nothing is merged: a person merges the revert on the code host.

        The service decides whether the work item can be reverted (409 `NOT_MERGED` unless its
        pull request was merged, 409 `REVERT_ALREADY_OPENED`, 422 `REVERT_NOT_SUPPORTED` when the
        code host cannot do it). On success the step is on the timeline (with the reason, redacted)
        and in the ledger, and the revert's link is kept for the Code tab."""
        item = await self._known(await self._latest(incident_id))
        if item.work_item_id is None:
            raise RuntimeError("the code fix has no SDLC work item id")
        reply = await self._post(
            work_item_path(item.work_item_id, "revert"), {"by": user.email, "reason": reason}
        )
        opened = revert_of(reply.data)
        item = await self._record(
            incident_id,
            "CODE_FIX_REVERT_REQUESTED",
            user,
            {"reason": Redactor().redact_text(reason), **opened},
            {"reason_digest": _digest(reason), **opened},
            reason="Asked for the merged fix to be reverted",
            set_fields={
                "revert_pr_url": opened.get("pr_url"),
                "revert_pr_number": opened.get("pr_number"),
            }
            if opened
            else None,
        )
        return await self._summarised(item)

    # --- helpers ---

    async def _summarised(self, item: SdlcWorkItem) -> CodeFixSummary:
        return summarise(
            item,
            await self.repo.count_for_incident(item.incident_id),
            await self.repo.watch_of(item.id),
        )

    async def _latest(self, incident_id: uuid.UUID) -> SdlcWorkItem:
        item = await self.repo.latest_for_incident(incident_id)
        if item is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="CODE_FIX_NOT_FOUND",
                message="No code fix has been approved for this incident",
            )
        return item

    @staticmethod
    async def _known(item: SdlcWorkItem) -> SdlcWorkItem:
        if item.work_item_id is None:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="CODE_FIX_NOT_SENT",
                message="The code fix has not reached the SDLC Service yet",
                details={"state": item.status},
            )
        return item

    async def _active(self, item: SdlcWorkItem) -> SdlcWorkItem:
        item = await self._known(item)
        if item.status not in ACTIVE_STATUSES:
            raise AppError(
                status_code=status.HTTP_409_CONFLICT,
                code="CODE_FIX_ENDED",
                message=f"The code fix has already ended ({item.status})",
                details={"state": item.status},
            )
        return item

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> SdlcReply:
        try:
            return await self.client.get(path, params)
        except SdlcError as exc:
            raise as_app_error(exc) from exc

    async def _post(self, path: str, payload: dict[str, Any]) -> SdlcReply:
        try:
            return await self.client.post(path, payload)
        except SdlcError as exc:
            raise as_app_error(exc) from exc

    async def _record(
        self,
        incident_id: uuid.UUID,
        entry: str,
        user: CurrentUser,
        data: dict[str, Any],
        ledger: dict[str, Any],
        *,
        reason: str,
        clear_question: bool = False,
        set_fields: dict[str, Any] | None = None,
    ) -> SdlcWorkItem:
        """The person's step is on the timeline and in the ledger, after the service took it."""
        incident = await IncidentTimeline(self.session).lock(incident_id)
        item = await self.repo.latest_for_incident(incident_id)
        if incident is None or item is None:
            raise RuntimeError("the incident or its code fix no longer exists")
        await self.session.refresh(item, with_for_update=True)
        if clear_question:
            item.open_question = None
        for name, value in (set_fields or {}).items():
            setattr(item, name, value)
        actor = AuditActor.user(user.email)
        common = {"work_item_id": item.work_item_id, "approval_id": str(item.approval_id)}
        await IncidentTimeline(self.session).append(
            incident_id, entry, actor=actor, data={**common, **data}
        )
        await AuditRepository(self.session).append_block(
            entry,
            {"incident_key": incident.incident_key, **common, **ledger},
            actor=actor,
            target_type="incident",
            target_id=str(incident_id),
            reason=reason,
        )
        await self.session.commit()
        return item
