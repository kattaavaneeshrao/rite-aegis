"""Turning what GitHub says into the service's signals: the one place CI, merge and close are read.

Each host has its own webhook receiver (`api.routes.github`, `api.routes.host_webhooks`); a host without one is read by the
poller alone (every `SDLC_GITHUB_POLL_SECONDS`).

Webhook deliveries and the poller are only *prompts*: both end in `sync_pull_request`, which asks GitHub for the current state
of the pull request and of CI for the commit this service published, and applies it. So a forged, replayed or reordered
prompt can at most cause one extra read; it cannot make the service believe something GitHub did not say.

Stale CI (README, "Risks and assumptions"): a result is only ever read for `work_items.head_sha`, the commit of the last publish,
and the signal carries that sha; the state machine ignores a `CiResult` whose sha is not the current head. A result for an
older commit therefore cannot mark untested code done or start a needless rework round.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import EventType, StepKind, WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.code_hosts import ci
from aegis_sdlc.integrations.code_hosts.github import split_repo
from aegis_sdlc.integrations.code_hosts.github_api import (
    GitHubError,
    GitHubNotFound,
    GitHubRateLimited,
    ReviewInfo,
)
from aegis_sdlc.integrations.code_hosts.port import PublishRefused
from aegis_sdlc.integrations.code_hosts.provider import (
    GITHUB,
    PROVIDERS,
    CodeHosts,
    GitReader,
    ReviewReader,
    resolve_reader,
    split_full_name,
)
from aegis_sdlc.integrations.code_hosts.webhooks import Hook
from aegis_sdlc.models.tables import Repository, WorkItem
from aegis_sdlc.pipeline.outcomes import ChangesRequested, CiResult, PrClosed, PrMerged
from aegis_sdlc.pipeline.service import on_signal
from aegis_sdlc.pipeline.signals import record_git_signal
from aegis_sdlc.repositories import github as github_repo
from aegis_sdlc.services import outbox, step_log
from aegis_sdlc.tasks.dispatch import TaskDispatcher
from aegis_sdlc.workspace import policy

logger = logging.getLogger(__name__)

_STAGE = "publisher"
# only people the repository has trusted can ask for a rework by reviewing (GitHub's `author_association`)
_TRUSTED_REVIEWERS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
_COMMENT_CHARS = 1000
HOST_NAMES = {"github": "GitHub", "gitlab": "GitLab", "bitbucket": "Bitbucket", "azure": "Azure DevOps"}
_LOGIN_CHARS = 60


@dataclass(frozen=True)
class PollResult:
    """What one poll pass did."""

    checked: int = 0
    acted: int = 0
    rate_limited: bool = False


def _login(value: str | None) -> str:
    return (
        "".join(ch for ch in (value or "github") if ch.isalnum() or ch in "-_[]")[:_LOGIN_CHARS] or "github"
    )


async def _note(
    factory: async_sessionmaker[AsyncSession],
    item_id: uuid.UUID,
    outcome: str,
    summary: str,
    *,
    now: datetime | None = None,
) -> list[str]:
    """Write one step-log line and queue a `step` event so the console shows it. Returns the event ids to deliver."""
    moment = now or datetime.now(UTC)
    async with factory() as session, session.begin():
        item = await session.get(WorkItem, item_id)
        if item is None:
            return []
        line = " ".join(policy.redact(summary).split())[:200]
        await step_log.append(
            session,
            work_item_id=item.id,
            stage=_STAGE,
            round=item.round,
            kind=StepKind.EVENT,
            input={"outcome": outcome},
            rationale=line,
            decision=outcome,
            output={"status": item.status},
            at=moment,
        )
        data: dict[str, JsonValue] = {
            "stage": _STAGE,
            "step": 0,
            "tool": None,
            "outcome": outcome,
            "summary": line,
        }
        event = await outbox.emit(session, item, EventType.STEP, data, now=moment)
        return [event.event_id]


async def _note_and_deliver(
    factory: async_sessionmaker[AsyncSession],
    dispatcher: TaskDispatcher,
    item_id: uuid.UUID,
    outcome: str,
    summary: str,
    now: datetime | None = None,
) -> None:
    for event_id in await _note(factory, item_id, outcome, summary, now=now):
        dispatcher.enqueue_event_delivery(event_id)


async def _change_ci_state(factory: async_sessionmaker[AsyncSession], item: WorkItem, state: str) -> bool:
    """Remember what CI said for this commit; True when that is news (so a note is written once per change)."""
    marker = f"{(item.head_sha or '')[:12]}:{state}"
    if item.ci_state == marker:
        return False
    async with factory() as session, session.begin():
        await github_repo.set_ci_state(session, item.id, marker)
    return True


async def sync_pull_request(
    factory: async_sessionmaker[AsyncSession],
    api: GitReader | CodeHosts,
    *,
    work_item_id: uuid.UUID,
    settings: Settings,
    dispatcher: TaskDispatcher,
    actor: str | None = None,
    now: datetime | None = None,
) -> str:
    """Read the pull request and its CI from GitHub and apply what changed. Safe to repeat.

    Args:
        factory: Session factory.
        api: The client that reads the host: one `GitReader` (GitHub), or `CodeHosts`, which picks GitHub or GitLab
            by the provider of the item's repository.
        work_item_id: The waiting item (`PR_OPEN` or `DONE`).
        settings: Provides the rework budget.
        dispatcher: Enqueues what the signals cause.
        actor: Who acted, when a webhook said (the closer of a pull request; GitHub does not say it on a read).
        now: Current time; defaults to the system clock.

    Returns:
        What happened, as a short code: `skipped`, `merged`, `closed`, `head_moved`, `no_head`, `ci_none`, `ci_running`,
        `ci_green`, `ci_red`.

    Raises:
        GitHubError: GitHub failed; `GitHubRateLimited` when it is rate limiting.
    """
    async with factory() as session:
        item = await session.get(WorkItem, work_item_id)
        if item is not None:
            session.expunge(item)
    if (
        item is None
        or item.pr_number is None
        or item.repository_id is None
        or item.status not in github_repo.WATCHED
    ):
        return "skipped"
    async with factory() as session:
        repository = await session.get(Repository, item.repository_id)
    provider = repository.provider if repository is not None else GITHUB
    reader = resolve_reader(api, provider, repository.host_url if repository is not None else None)
    if reader is None:
        return "skipped"
    try:
        owner, name = split_full_name(provider, item.repo_full_name)
    except PublishRefused:
        return "skipped"
    pull = await reader.get_pull(owner, name, item.pr_number)
    if pull.merged:
        await record_git_signal(
            factory,
            repository_id=item.repository_id,
            pr_number=item.pr_number,
            signal=PrMerged(by=_login(pull.merged_by or actor)),
            settings=settings,
            dispatcher=dispatcher,
            now=now,
        )
        return "merged"
    if pull.state == "closed":
        await record_git_signal(
            factory,
            repository_id=item.repository_id,
            pr_number=item.pr_number,
            signal=PrClosed(by=_login(actor)),
            settings=settings,
            dispatcher=dispatcher,
            now=now,
        )
        return "closed"
    if item.head_sha is None:
        return "no_head"
    if pull.head_sha != item.head_sha:
        # someone pushed to the branch: CI for that commit is not for what was reviewed, so it is not read
        if await _change_ci_state(factory, item, f"moved-{pull.head_sha[:12]}"):
            await _note_and_deliver(
                factory,
                dispatcher,
                item.id,
                "head_moved",
                f"the branch was changed on GitHub (now {pull.head_sha[:12]}); CI is read only for {item.head_sha[:12]}",
                now,
            )
        return "head_moved"
    if item.status != WorkItemStatus.PR_OPEN.value:
        return "skipped"
    summary = ci.summarize(await reader.ci_evidence(owner, name, item.head_sha))
    if summary.verdict in ("none", "running"):
        if summary.verdict == "running" and await _change_ci_state(factory, item, "running"):
            await _note_and_deliver(
                factory, dispatcher, item.id, "ci_running", f"CI is running on {item.head_sha[:12]}", now
            )
        return f"ci_{summary.verdict}"
    state = summary.verdict
    changed = await _change_ci_state(factory, item, state)
    await record_git_signal(
        factory,
        repository_id=item.repository_id,
        pr_number=item.pr_number,
        signal=CiResult(state=state, detail=summary.detail, head_sha=item.head_sha),
        settings=settings,
        dispatcher=dispatcher,
        now=now,
    )
    if changed:
        await _note_and_deliver(
            factory,
            dispatcher,
            item.id,
            f"ci_{state}",
            f"CI is {state} on {item.head_sha[:12]}" + (f": {summary.detail}" if summary.detail else ""),
            now,
        )
    return f"ci_{state}"


async def _verified_review(api: GitReader | CodeHosts, hook: Hook) -> ReviewInfo | None:
    """The review as GitHub reports it now, or None when it cannot stand behind a rework request.

    The queued payload is only a prompt: who reviewed, in which state, with what text and as what (owner, member...) is
    read again here, so anyone who can write to the queue cannot forge a "changes requested" review.

    Raises:
        GitHubError: GitHub failed (the task retries); a missing review is `None`, not an error.
    """
    reader = resolve_reader(api, GITHUB, None)
    if hook.review_id is None or hook.pr_number is None or not isinstance(reader, ReviewReader):
        return None
    try:
        owner, name = split_repo(hook.repository)
        review = await reader.get_review(owner, name, hook.pr_number, hook.review_id)
    except (PublishRefused, GitHubNotFound):
        return None
    if review.state != "changes_requested" or review.association not in _TRUSTED_REVIEWERS:
        return None
    return review


async def handle_review(
    factory: async_sessionmaker[AsyncSession],
    hook: Hook,
    *,
    work_item_id: uuid.UUID,
    settings: Settings,
    dispatcher: TaskDispatcher,
    api: GitReader | CodeHosts | None = None,
    now: datetime | None = None,
) -> str:
    """A review on the pull request: shown in the console, and (if configured) a rework request.

    A "changes requested" review starts a rework round only when `SDLC_GITHUB_REVIEW_TRIGGERS_REWORK` is on and GitHub
    itself (a fresh read of the review through `api`, not the queued payload) says the review requests changes and the
    reviewer is an owner, member or collaborator of the repository. Its text, read from GitHub, goes to the Coder as data,
    redacted and cut.

    Raises:
        GitHubError: GitHub failed while the review was read; nothing was noted yet, so the task can retry.
    """
    who = _login(hook.sender)
    host = HOST_NAMES.get(hook.provider, "GitHub")
    if hook.review_state == "approved":
        await _note_and_deliver(
            factory, dispatcher, work_item_id, "in_review", f"approved by {who} on {host}", now
        )
        return "approved"
    if hook.review_state == "changes_requested":
        review = (
            await _verified_review(api, hook)
            if api is not None
            and settings.github_review_triggers_rework
            and hook.review_association in _TRUSTED_REVIEWERS
            else None
        )
        await _note_and_deliver(
            factory, dispatcher, work_item_id, "changes_requested", f"{who} requested changes on {host}", now
        )
        if review is not None:
            comment = " ".join(policy.redact(review.body).split())[:_COMMENT_CHARS]
            reviewer = f"github:{_login(review.user)}"
            await on_signal(
                factory,
                work_item_id=work_item_id,
                signal=ChangesRequested(by=reviewer, comments=[comment or "changes requested"]),
                settings=settings,
                dispatcher=dispatcher,
                now=now,
            )
            return "changes_requested_rework"
        return "changes_requested"
    await _note_and_deliver(factory, dispatcher, work_item_id, "in_review", f"{who} commented on {host}", now)
    return "commented"


async def handle_hook(
    factory: async_sessionmaker[AsyncSession],
    api: GitReader | CodeHosts,
    hook: Hook,
    *,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime | None = None,
) -> list[str]:
    """Apply one verified webhook to every client's repository that matches it.

    CI events are matched on the head commit: a check run, suite or status for a commit that is no item's current head is
    ignored (`stale`). Pull request events are matched on the pull request number.

    Returns:
        One result code per matching item (`stale` or `ignored` when nothing matched).
    """
    results: list[str] = []
    async with factory() as session:
        repositories = await github_repo.allowed_repositories(session, hook.repository, hook.provider)
        matches: list[WorkItem] = []
        for repository in repositories:
            if hook.head_sha is not None:
                matches.extend(await github_repo.watched_by_head(session, repository.id, hook.head_sha))
            elif hook.pr_number is not None:
                found = await github_repo.watched_by_pull_request(session, repository.id, hook.pr_number)
                if found is not None:
                    matches.append(found)
        item_ids = [item.id for item in matches]
    if not item_ids:
        return ["stale" if hook.head_sha is not None else "ignored"]
    for item_id in item_ids:
        if hook.event == "pull_request_review":
            results.append(
                await handle_review(
                    factory,
                    hook,
                    work_item_id=item_id,
                    settings=settings,
                    dispatcher=dispatcher,
                    api=api,
                    now=now,
                )
            )
        else:
            results.append(
                await sync_pull_request(
                    factory,
                    api,
                    work_item_id=item_id,
                    settings=settings,
                    dispatcher=dispatcher,
                    actor=hook.sender,
                    now=now,
                )
            )
    return results


async def poll_pull_requests(
    factory: async_sessionmaker[AsyncSession],
    api: GitReader | CodeHosts,
    *,
    settings: Settings,
    dispatcher: TaskDispatcher,
    now: datetime | None = None,
) -> PollResult:
    """Look at the pull requests that are due, a batch at a time (the beat runs this every minute).

    A watched pull request is read each `SDLC_GITHUB_POLL_SECONDS` when its host has no webhook configured, and only as a
    safety net each `SDLC_GITHUB_POLL_SAFETY_SECONDS` when it has (`Settings.webhook_configured`, per host). A rate limit stops the pass and makes the unread items due again at once; GitHub's
    `Retry-After` is honoured inside the client, and anything longer ends the pass instead of blocking a worker.
    """
    moment = now or datetime.now(UTC)
    # a host with a webhook is read as a safety net only; a host without one is read every `github_poll_seconds`
    no_webhook = [p for p in PROVIDERS if not settings.webhook_configured(p)]
    interval = (
        settings.github_poll_seconds
        if len(no_webhook) == len(PROVIDERS)
        else settings.github_poll_safety_seconds
    )
    async with factory() as session, session.begin():
        due = await github_repo.claim_for_poll(
            session,
            moment - timedelta(seconds=interval),
            moment,
            settings.github_poll_batch,
            fast_cutoff=moment - timedelta(seconds=settings.github_poll_seconds),
            fast_providers=no_webhook,
        )
    checked = acted = 0
    for position, item_id in enumerate(due):
        try:
            result = await sync_pull_request(
                factory, api, work_item_id=item_id, settings=settings, dispatcher=dispatcher, now=moment
            )
        except GitHubRateLimited as exc:
            logger.warning(
                "poll stopped by a rate limit", extra={"context": {"retry_after": exc.retry_after}}
            )
            async with factory() as session, session.begin():
                await github_repo.release_poll_claim(session, due[position:])
            return PollResult(checked, acted, rate_limited=True)
        except (GitHubError, PublishRefused) as exc:
            logger.warning("poll of a pull request failed", extra={"context": {"error": str(exc)[:200]}})
            continue
        checked += 1
        acted += int(result in ("merged", "closed", "ci_green", "ci_red"))
    return PollResult(checked, acted)
