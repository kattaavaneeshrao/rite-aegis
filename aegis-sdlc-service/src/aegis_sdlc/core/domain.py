"""Statuses and event types of a work item, written once.

The Alembic revision spells the same lists out literally (migrations never import app code);
a test compares the two so they cannot drift.
"""

from __future__ import annotations

from enum import StrEnum


class WorkItemStatus(StrEnum):
    RECEIVED = "RECEIVED"
    REJECTED = "REJECTED"
    ACCEPTED = "ACCEPTED"
    PRE_QA = "PRE_QA"
    ENVIRONMENT_ISSUE = "ENVIRONMENT_ISSUE"
    NOT_REPRODUCIBLE = "NOT_REPRODUCIBLE"
    PLANNING = "PLANNING"
    NEEDS_INFO = "NEEDS_INFO"
    WRITING_TEST = "WRITING_TEST"
    CODING = "CODING"
    TESTING = "TESTING"
    SCANNING = "SCANNING"
    REVIEWING = "REVIEWING"
    PR_OPEN = "PR_OPEN"
    DONE = "DONE"
    MERGED = "MERGED"
    DEPLOYING = "DEPLOYING"
    POST_QA = "POST_QA"
    RESOLVED = "RESOLVED"
    CLOSED = "CLOSED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class EventType(StrEnum):
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    NEEDS_INFO = "needs_info"
    NOT_REPRODUCIBLE = "not_reproducible"
    ENVIRONMENT_ISSUE = "environment_issue"
    PR_OPENED = "pr_opened"
    DONE = "done"
    REWORK = "rework"
    MERGED = "merged"
    DEPLOYED = "deployed"
    POST_QA_FAILED = "post_qa_failed"
    RESOLVED = "resolved"
    CLOSED = "closed"
    FAILED = "failed"
    # a person asked for the revert of a merged fix and the revert pull request is open (never merged by us)
    REVERT_OPENED = "revert_opened"
    # progress of a stage's agent loop: one short line per step (see `agents.step_events`)
    STEP = "step"


class StepKind(StrEnum):
    DECISION = "decision"
    CHECK = "check"
    MODEL_CALL = "model_call"
    TOOL_CALL = "tool_call"
    EVENT = "event"


class RepoHost(StrEnum):
    GITHUB = "github"


class GitProvider(StrEnum):
    """Which code host a repository lives on (`repositories.provider`)."""

    GITHUB = "github"
    GITLAB = "gitlab"
    BITBUCKET = "bitbucket"
    AZURE = "azure"


class RejectionReason(StrEnum):
    """Why intake refused a work item; sent to the client as `reason` in the `rejected` event."""

    APPROVER_IS_REQUESTER = "approver_is_requester"
    REPOSITORY_NOT_ALLOWED = "repository_not_allowed"
    DAILY_LIMIT_REACHED = "daily_limit_reached"
    OPEN_PR_LIMIT_REACHED = "open_pr_limit_reached"
    APPROVAL_NOT_RECORDED = "approval_not_recorded"
    APPROVAL_MISMATCH = "approval_mismatch"
    APPROVAL_UNVERIFIABLE = "approval_unverifiable"


# Counts toward the daily limit: everything that got past intake, including items that later ended.
ACCEPTED_OR_LATER = tuple(
    s for s in WorkItemStatus if s not in (WorkItemStatus.RECEIVED, WorkItemStatus.REJECTED)
)

# Holds a pull-request slot: accepted and not yet finished (DONE still awaits a person's merge or close).
OPEN_STATUSES = (
    WorkItemStatus.ACCEPTED,
    WorkItemStatus.PRE_QA,
    WorkItemStatus.ENVIRONMENT_ISSUE,
    WorkItemStatus.PLANNING,
    WorkItemStatus.NEEDS_INFO,
    WorkItemStatus.WRITING_TEST,
    WorkItemStatus.CODING,
    WorkItemStatus.TESTING,
    WorkItemStatus.SCANNING,
    WorkItemStatus.REVIEWING,
    WorkItemStatus.PR_OPEN,
    WorkItemStatus.DONE,
)


class Stage(StrEnum):
    """A unit of work the orchestrator hands to a stage runner."""

    PRE_QA = "pre_qa"
    PLANNER = "planner"
    QA = "qa"
    CODER = "coder"
    TESTER = "tester"
    SCANNER = "scanner"
    REVIEWER = "reviewer"
    PUBLISHER = "publisher"
    DEPLOY_CHECKER = "deploy_checker"
    POST_QA = "post_qa"


class StageRunStatus(StrEnum):
    DISPATCHED = "dispatched"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    ABANDONED = "abandoned"


# An item in one of these holds a work slot. Waiting statuses (ACCEPTED, NEEDS_INFO, PR_OPEN, DONE,
# ENVIRONMENT_ISSUE, DEPLOYING) hold none. WRITING_TEST is kept for rows written before the v5 flow.
ACTIVE_STATUSES = (
    WorkItemStatus.PRE_QA,
    WorkItemStatus.PLANNING,
    WorkItemStatus.WRITING_TEST,
    WorkItemStatus.CODING,
    WorkItemStatus.TESTING,
    WorkItemStatus.SCANNING,
    WorkItemStatus.REVIEWING,
    WorkItemStatus.POST_QA,
)

TERMINAL_STATUSES = (
    WorkItemStatus.REJECTED,
    WorkItemStatus.NOT_REPRODUCIBLE,
    WorkItemStatus.RESOLVED,
    WorkItemStatus.CLOSED,
    WorkItemStatus.FAILED,
    WorkItemStatus.CANCELLED,
)

# The stage run that works on an item while it is in this status.
STAGE_FOR_STATUS = {
    WorkItemStatus.PRE_QA: Stage.PRE_QA,
    WorkItemStatus.PLANNING: Stage.PLANNER,
    WorkItemStatus.WRITING_TEST: Stage.QA,
    WorkItemStatus.CODING: Stage.CODER,
    WorkItemStatus.TESTING: Stage.TESTER,
    WorkItemStatus.SCANNING: Stage.SCANNER,
    WorkItemStatus.REVIEWING: Stage.REVIEWER,
    WorkItemStatus.PR_OPEN: Stage.PUBLISHER,
    WorkItemStatus.DEPLOYING: Stage.DEPLOY_CHECKER,
    WorkItemStatus.POST_QA: Stage.POST_QA,
}
