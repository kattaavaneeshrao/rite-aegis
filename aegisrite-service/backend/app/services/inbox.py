"""What is waiting on one person (the console home page, GET /me/inbox).

Read-only. Roles decide what a person may act on (APPROVAL_ROLES, decision G29) and the second-
person rule (G30) hides what they caused: an approval they requested, or one on an incident they
raised. Aegis has no per-person product visibility, so everyone sees every product they hold a
role for. Each item has one primary action; items are sorted by priority, then oldest first.
"""

import contextlib
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.approval import Approval
from app.models.incident import TERMINAL_STATES, Incident
from app.models.sdlc import (
    DONE,
    ENVIRONMENT_ISSUE,
    NEEDS_INFO,
    WATCH_FLAGGED,
    WATCH_REOPENED,
    SdlcWatch,
    SdlcWorkItem,
)
from app.schemas.auth import CurrentUser
from app.schemas.inbox import INBOX_KINDS, InboxAction, InboxItem, InboxKind, InboxRead
from app.sdlc.repository import SdlcRepository

PRIORITY_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}


def _lower(value: str | None) -> str:
    return (value or "").strip().lower()


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


class InboxService:
    def __init__(self, session: AsyncSession, *, now: datetime | None = None) -> None:
        self.session = session
        self.now = now or datetime.now(UTC)

    def _item(
        self,
        kind: InboxKind,
        incident: Incident,
        *,
        since: datetime,
        detail: str,
        action: InboxAction,
        ref: str,
    ) -> InboxItem:
        since = _aware(since)
        return InboxItem(
            id=f"{kind}:{ref}",
            kind=kind,
            incident_id=str(incident.id),
            incident_key=incident.incident_key,
            incident_title=incident.display_title or incident.title,
            product=incident.product,
            environment=incident.environment,
            priority=incident.priority,
            since=since,
            age_seconds=max(0, int((self.now - since).total_seconds())),
            detail=detail,
            action=action,
        )

    async def read(self, user: CurrentUser) -> InboxRead:
        me = _lower(user.email)
        can_decide = any(user.has_role(role) for role in settings.approver_roles)
        items: list[InboxItem] = []
        seen: set[uuid.UUID] = set()  # incidents with an item other than "assigned"
        if can_decide:
            for batch in (
                await self._approvals(me),
                await self._code_fixes(me),
                await self._work_items(me),
                await self._came_back(me),
            ):
                items.extend(batch)
                seen.update(uuid.UUID(item.incident_id) for item in batch)
        items.extend(await self._assigned(me, seen))
        items.sort(key=lambda i: (PRIORITY_RANK.get(i.priority, 9), -i.age_seconds, i.id))
        counts: dict[str, int] = dict.fromkeys(INBOX_KINDS, 0)
        for item in items:
            counts[item.kind] += 1
        return InboxRead(total=len(items), counts=counts, items=items)

    # --- kinds ---

    async def _approvals(self, me: str) -> list[InboxItem]:
        rows = await self.session.execute(
            select(Approval, Incident)
            .join(Incident, Incident.id == Approval.incident_id)
            .where(Approval.state == "pending")
        )
        out = []
        for approval, incident in rows.all():
            if me in {_lower(approval.requested_by), _lower(approval.raised_by)}:
                continue  # the second-person rule
            out.append(
                self._item(
                    "approval",
                    incident,
                    since=approval.requested_at,
                    detail=f"Approve {approval.action_code} on {approval.entity}",
                    action=InboxAction(
                        label="Review and approve",
                        type="navigate",
                        target=f"/incident/{incident.id}",
                    ),
                    ref=str(approval.id),
                )
            )
        return out

    async def _code_fixes(self, me: str) -> list[InboxItem]:
        repo = SdlcRepository(self.session)
        rows = await self.session.scalars(
            select(Incident).where(Incident.status == "AWAITING_CODE_FIX")
        )
        out = []
        for incident in rows:
            decision = await repo.latest_code_change_decision(incident.id)
            if decision is None or await repo.active_for_incident(incident.id) is not None:
                continue
            raised_by = await repo.raised_by(incident.id)
            if me in {_lower(decision.requested_by), _lower(raised_by)}:
                continue
            out.append(
                self._item(
                    "code_fix_approval",
                    incident,
                    since=decision.evaluated_at,
                    detail="A code change is proposed and needs your approval",
                    action=InboxAction(
                        label="Review code fix",
                        type="navigate",
                        target=f"/incident/{incident.id}",
                    ),
                    ref=str(incident.id),
                )
            )
        return out

    async def _work_items(self, me: str) -> list[InboxItem]:
        """Agent questions, environment issues and pull requests, for whoever owns the incident
        or took part in the fix (an incident with no owner is for any approver)."""
        repo = SdlcRepository(self.session)
        rows = await self.session.execute(
            select(SdlcWorkItem, Incident)
            .join(Incident, Incident.id == SdlcWorkItem.incident_id)
            .where(SdlcWorkItem.status.in_((NEEDS_INFO, ENVIRONMENT_ISSUE, DONE)))
        )
        out = []
        for item, incident in rows.all():
            raised_by = await repo.raised_by(incident.id)
            involved = {
                _lower(item.approver),
                _lower(item.requester),
                _lower(incident.owner),
                _lower(incident.owner_contact),
                _lower(raised_by),
            }
            if incident.owner is not None and me not in involved:
                continue
            target = f"/incident/{incident.id}"
            if item.status == NEEDS_INFO:
                question = item.open_question or {}
                since = item.updated_at
                with contextlib.suppress(KeyError, ValueError):
                    since = datetime.fromisoformat(str(question["asked_at"]).replace("Z", "+00:00"))
                out.append(
                    self._item(
                        "question",
                        incident,
                        since=since,
                        detail=str(question.get("question", "")).strip()[:200]
                        or "The coding agent has a question",
                        action=InboxAction(label="Answer", type="navigate", target=target),
                        ref=str(item.id),
                    )
                )
            elif item.status == ENVIRONMENT_ISSUE:
                out.append(
                    self._item(
                        "environment_issue",
                        incident,
                        since=item.updated_at,
                        detail="Pre QA found a problem with the environment; fix it, then confirm",
                        action=InboxAction(
                            label="Confirm resolved",
                            type="api",
                            method="POST",
                            target=f"/api/v1/incidents/{incident.id}/sdlc/environment-resolved",
                            body={},
                            confirm=(
                                "Confirm the environment problem is fixed? "
                                "The coding work will be closed."
                            ),
                        ),
                        ref=str(item.id),
                    )
                )
            elif item.mr_url:
                out.append(
                    self._item(
                        "pr_review",
                        incident,
                        since=item.updated_at,
                        detail="The pull request is ready for review",
                        action=InboxAction(
                            label="Review pull request", type="external", target=item.mr_url
                        ),
                        ref=str(item.id),
                    )
                )
        return out

    async def _came_back(self, me: str) -> list[InboxItem]:
        """Incidents whose fix was watched and the error returned: the latest watch of an incident
        still open, with no new fix running."""
        latest = (
            select(SdlcWatch.incident_id, func.max(SdlcWatch.created_at).label("at"))
            .group_by(SdlcWatch.incident_id)
            .subquery()
        )
        rows = await self.session.execute(
            select(SdlcWatch, Incident)
            .join(
                latest,
                (latest.c.incident_id == SdlcWatch.incident_id)
                & (latest.c.at == SdlcWatch.created_at),
            )
            .join(Incident, Incident.id == SdlcWatch.incident_id)
            .where(
                SdlcWatch.status.in_((WATCH_REOPENED, WATCH_FLAGGED)),
                Incident.status.not_in(TERMINAL_STATES),
            )
        )
        repo = SdlcRepository(self.session)
        out = []
        for watch, incident in rows.all():
            if await repo.active_for_incident(incident.id) is not None:
                continue
            if incident.owner is not None and me not in {
                _lower(incident.owner),
                _lower(incident.owner_contact),
            }:
                continue
            flagged = watch.status == WATCH_FLAGGED
            out.append(
                self._item(
                    "came_back",
                    incident,
                    since=watch.ended_at or watch.updated_at,
                    detail=(
                        "The error came back again after an earlier reopen: look into it"
                        if flagged
                        else "The error came back after the fix: a new fix needs approving"
                    ),
                    action=InboxAction(
                        label="Look into it" if flagged else "Review",
                        type="navigate",
                        target=f"/incident/{incident.id}",
                    ),
                    ref=str(watch.id),
                )
            )
        return out

    async def _assigned(self, me: str, seen: set[uuid.UUID]) -> list[InboxItem]:
        """Open incidents routed to this person (the owner on the System Map), with nothing else
        in the inbox already pointing at them."""
        rows = await self.session.scalars(
            select(Incident).where(
                Incident.status.not_in(TERMINAL_STATES),
                (func.lower(Incident.owner) == me) | (func.lower(Incident.owner_contact) == me),
            )
        )
        return [
            self._item(
                "assigned",
                incident,
                since=incident.first_seen_at,
                detail="Assigned to you",
                action=InboxAction(
                    label="Open incident", type="navigate", target=f"/incident/{incident.id}"
                ),
                ref=str(incident.id),
            )
            for incident in rows
            if incident.id not in seen
        ]
