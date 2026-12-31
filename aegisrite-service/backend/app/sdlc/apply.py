"""What each SDLC event does to a work item (Aegis v2 Phase 6).

`apply` changes the work item and says what goes on the incident's timeline. It does no I/O and
decides nothing about order or repeats: the receiver (app.sdlc.events) has checked those. What an
event means for the incident itself (Verify's log check after a merge, Planning again after a
close or a failure) is the workflow's, told through a signal.

| event            | work item                        | timeline                    |
|------------------|----------------------------------|-----------------------------|
| accepted         | ACCEPTED                         | CODE_FIX_ACCEPTED           |
| rejected         | REJECTED, with the reason        | CODE_FIX_REFUSED            |
| needs_info       | NEEDS_INFO, the open question    | CODE_FIX_QUESTION           |
| not_reproducible | NOT_REPRODUCIBLE (final), badge  | CODE_FIX_NOT_REPRODUCED     |
| environment_issue| ENVIRONMENT_ISSUE (a person acts)| CODE_FIX_ENVIRONMENT_ISSUE  |
| pr_opened        | PR_OPEN, the pull request URL    | CODE_FIX_PR_OPENED          |
| done             | DONE (CI is green), the summary  | CODE_FIX_READY              |
| rework           | CODING, the round                | CODE_FIX_REWORK             |
| merged           | MERGED (not final)               | CODE_FIX_MERGED             |
| deployed         | POST_QA (the app runs the merge) | CODE_FIX_DEPLOYED           |
| post_qa_failed   | CODING, the round                | CODE_FIX_POST_QA_FAILED     |
| resolved         | RESOLVED (final), what was seen  | CODE_FIX_RESOLVED           |
| closed           | CLOSED                           | CODE_FIX_CLOSED             |
| failed           | FAILED (CANCELLED if cancelled)  | CODE_FIX_FAILED             |
| revert_opened    | none: the revert pull request    | CODE_FIX_REVERT_OPENED      |
|                  | link is kept (any status)        |                             |
"""

from collections.abc import Callable
from typing import Any

from app.models.sdlc import (
    ACCEPTED,
    ACTIVE_STATUSES,
    CANCELLED,
    CLOSED,
    CODING,
    DEPLOYING,
    DONE,
    ENVIRONMENT_ISSUE,
    FAILED,
    MAX_ROUNDS,
    MERGED,
    NEEDS_INFO,
    NOT_REPRODUCIBLE,
    POST_QA,
    PR_OPEN,
    RECEIVED,
    REJECTED,
    RESOLVED,
    SUBMITTING,
    SdlcWorkItem,
)
from app.sdlc.schemas import SdlcEventIn

TEXT_LIMIT = 2000

# Where each event may arrive from. An event is only ever applied to a work item that is still
# active; these narrow it further. `accepted` and `rejected` can overtake the answer to the send,
# so `SUBMITTING` is allowed.
VALID_FROM: dict[str, tuple[str, ...]] = {
    "accepted": (SUBMITTING, RECEIVED),
    "rejected": (SUBMITTING, RECEIVED),
    "needs_info": ACTIVE_STATUSES,
    "not_reproducible": ACTIVE_STATUSES,
    "pr_opened": ACTIVE_STATUSES,
    "done": tuple(s for s in ACTIVE_STATUSES if s != DONE),
    "rework": ACTIVE_STATUSES,
    "environment_issue": ACTIVE_STATUSES,
    "merged": (PR_OPEN, DONE, CODING),
    "deployed": (MERGED, DEPLOYING),
    "post_qa_failed": (MERGED, DEPLOYING, POST_QA),
    "resolved": (MERGED, DEPLOYING, POST_QA),
    "closed": (PR_OPEN, DONE, CODING, ENVIRONMENT_ISSUE),
    "failed": ACTIVE_STATUSES,
    # informational: it follows a merge in any status (the item may be RESOLVED or FAILED by then)
    "revert_opened": (),
}
# Events that change no status and may arrive after the work item has ended.
INFORMATIONAL = frozenset({"revert_opened"})
TIMELINE_TYPE = {
    "accepted": "CODE_FIX_ACCEPTED",
    "rejected": "CODE_FIX_REFUSED",
    "needs_info": "CODE_FIX_QUESTION",
    "not_reproducible": "CODE_FIX_NOT_REPRODUCED",
    "pr_opened": "CODE_FIX_PR_OPENED",
    "done": "CODE_FIX_READY",
    "rework": "CODE_FIX_REWORK",
    "environment_issue": "CODE_FIX_ENVIRONMENT_ISSUE",
    "merged": "CODE_FIX_MERGED",
    "deployed": "CODE_FIX_DEPLOYED",
    "post_qa_failed": "CODE_FIX_POST_QA_FAILED",
    "resolved": "CODE_FIX_RESOLVED",
    "closed": "CODE_FIX_CLOSED",
    "failed": "CODE_FIX_FAILED",
    "revert_opened": "CODE_FIX_REVERT_OPENED",
}
# `failed` reasons that are not a failure of the work itself.
CANCELLED_REASON = "cancelled"
# `closed` after `environment_issue`: a person confirmed the environment is fixed.
ENVIRONMENT_RESOLVED = "environment_resolved"

Data = dict[str, Any]
Handler = Callable[[SdlcWorkItem, SdlcEventIn], Data]


def _text(value: object, limit: int = TEXT_LIMIT) -> str:
    return " ".join(str(value or "").split())[:limit]


def _url(data: Data) -> str | None:
    value = data.get("pr_url")
    return str(value)[:2000] if isinstance(value, str) and value else None


def _accepted(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    item.status = ACCEPTED
    return {}


def _rejected(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    item.status = REJECTED
    item.end_reason = _text(event.data.get("reason"), 48) or None
    item.end_detail = _text(event.data.get("detail")) or None
    return {"reason": item.end_reason, "detail": item.end_detail}


def _needs_info(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    question = {
        "id": _text(event.data.get("question_id"), 64),
        "question": _text(event.data.get("question"), 4000),
        "stage": _text(event.data.get("stage"), 24) or None,
        "asked_at": event.occurred_at.isoformat(),
        "reminder": event.data.get("reminder") is True,
    }
    item.status = NEEDS_INFO
    item.open_question = question
    return {**question, "approver": item.approver}


def _not_reproducible(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    item.status = NOT_REPRODUCIBLE
    item.not_reproduced = True
    item.open_question = None
    item.not_reproduced_reason = _text(event.data.get("reason")) or None
    return {"reason": item.not_reproduced_reason}


def _app_down(value: object) -> Data | None:
    """What Pre QA found when the deployed app did not answer at all, as short fields (or None)."""
    if not isinstance(value, dict):
        return None
    causes = value.get("likely_causes")
    started = value.get("started_in_sandbox")
    return {
        "probe": _text(value.get("probe"), 600) or None,
        "deployed_commit": _text(value.get("deployed_commit"), 64) or None,
        "commit_source": _text(value.get("commit_source"), 200) or None,
        "started_in_sandbox": started if isinstance(started, bool) else None,
        "sandbox_result": _text(value.get("sandbox_result"), 600) or None,
        "likely_causes": [_text(c, 300) for c in causes[:6] if _text(c)]
        if isinstance(causes, list)
        else [],
    }


def _environment_issue(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    """Pre QA reproduced the problem but the environment is at fault: a person acts.

    `reproduced_on` and `app_down` say how it was reproduced when the deployed app was down (the
    same commit was started in a sandbox); both are absent for a problem seen on the deployed app.
    """
    item.status = ENVIRONMENT_ISSUE
    item.open_question = None
    suggested = _text(event.data.get("suggested_fix")) or None
    return {
        "summary": _text(event.data.get("summary")) or None,
        "suggested_fix": suggested,
        "evidence": _text(event.data.get("evidence"), 4000) or None,
        "reproduced_on": _text(event.data.get("reproduced_on"), 64) or None,
        "app_down": _app_down(event.data.get("app_down")),
    }


def _pr_opened(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    item.status = PR_OPEN
    item.mr_url = _url(event.data) or item.mr_url
    item.open_question = None
    return {
        "pr_url": item.mr_url,
        "pr_number": event.data.get("pr_number"),
        "branch": _text(event.data.get("branch"), 255) or None,
    }


def _done(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    item.status = DONE
    item.mr_url = _url(event.data) or item.mr_url
    item.open_question = None
    summary = event.data.get("summary")
    item.summary = summary if isinstance(summary, dict) else item.summary
    return {"pr_url": item.mr_url, "summary": item.summary, "approver": item.approver}


def _rework(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    item.status = CODING
    item.open_question = None
    details = event.data.get("details")
    return {
        "round": item.round,
        "max_rounds": MAX_ROUNDS,
        "cause": _text(event.data.get("cause"), 32) or None,
        "details": details if isinstance(details, dict) else {},
    }


def _merged(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    item.status = MERGED
    item.mr_url = _url(event.data) or item.mr_url
    item.open_question = None
    summary = event.data.get("summary")
    item.summary = summary if isinstance(summary, dict) and summary else item.summary
    return {
        "pr_url": item.mr_url,
        "merged_by": _text(event.data.get("merged_by"), 128) or None,
        "summary": item.summary,
    }


def _deployed(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    """The app runs the merged commit; Post QA verifies it next."""
    item.status = POST_QA
    return {
        "head_sha": _text(event.data.get("head_sha"), 64) or None,
        "evidence": _text(event.data.get("evidence"), 4000) or None,
    }


def _post_qa_failed(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    """Post QA did not verify the deployed app: the item is planned again in the given round."""
    item.status = CODING
    item.open_question = None
    return {
        "round": item.round,
        "max_rounds": MAX_ROUNDS,
        "details": _text(event.data.get("details"), 4000) or None,
    }


def _resolved(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    """Post QA verified the deployed app. Only recorded: the incident is closed by Oversight's
    7-day watch, which starts from what is kept here."""
    item.status = RESOLVED
    item.open_question = None
    summary = event.data.get("summary")
    recorded: Data = {
        "evidence": _text(event.data.get("evidence"), 4000) or None,
        "error_signature": _text(event.data.get("error_signature"), 500) or None,
        "merge_sha": _text(event.data.get("merge_sha"), 64) or None,
        "deployed_at": _text(event.data.get("deployed_at"), 40) or None,
        "pr_url": _url(event.data),
    }
    item.mr_url = recorded["pr_url"] or item.mr_url
    item.summary = {**(summary if isinstance(summary, dict) else {}), "resolved": recorded}
    return recorded


def _closed(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    item.status = CLOSED
    item.mr_url = _url(event.data) or item.mr_url
    item.open_question = None
    if event.data.get("reason") == ENVIRONMENT_RESOLVED:
        item.end_reason = ENVIRONMENT_RESOLVED
        by = _text(event.data.get("by"), 128) or None
        return {"reason": ENVIRONMENT_RESOLVED, "by": by, "closed_by": by}
    item.end_reason = "closed"
    return {"pr_url": item.mr_url, "closed_by": _text(event.data.get("closed_by"), 128) or None}


def _failed(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    reason = _text(event.data.get("reason"), 48) or "stage_failed"
    item.status = CANCELLED if reason == CANCELLED_REASON else FAILED
    item.end_reason = reason
    item.end_detail = _text(event.data.get("detail")) or None
    item.open_question = None
    return {"reason": reason, "detail": item.end_detail, "approver": item.approver}


def _revert_opened(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    """A revert pull request is open on the code host: keep its link; the status stays."""
    url = _url(event.data)
    number = event.data.get("pr_number")
    item.revert_pr_url = url or item.revert_pr_url
    if isinstance(number, int) and not isinstance(number, bool):
        item.revert_pr_number = number
    return {"pr_url": item.revert_pr_url, "pr_number": item.revert_pr_number}


HANDLERS: dict[str, Handler] = {
    "accepted": _accepted,
    "rejected": _rejected,
    "needs_info": _needs_info,
    "not_reproducible": _not_reproducible,
    "pr_opened": _pr_opened,
    "done": _done,
    "rework": _rework,
    "environment_issue": _environment_issue,
    "merged": _merged,
    "deployed": _deployed,
    "post_qa_failed": _post_qa_failed,
    "resolved": _resolved,
    "closed": _closed,
    "failed": _failed,
    "revert_opened": _revert_opened,
}


def why_not(item: SdlcWorkItem, event: SdlcEventIn) -> str | None:
    """Why the event cannot be applied to the work item as it is, or None when it can."""
    if event.type in INFORMATIONAL:
        return None
    if item.status not in ACTIVE_STATUSES:
        return f"the work item is already {item.status}"
    if item.status not in VALID_FROM[event.type]:
        return f"a {event.type} event does not follow {item.status}"
    return None


def apply(item: SdlcWorkItem, event: SdlcEventIn) -> Data:
    """Change the work item as the event says; returns the timeline entry's data.

    The caller has checked `why_not`. The round only goes up, within the service's budget.
    """
    reported = (
        event.data.get("round") if event.type in ("rework", "post_qa_failed") else event.round
    )
    if isinstance(reported, int) and not isinstance(reported, bool):
        item.round = max(item.round, min(max(reported, 1), MAX_ROUNDS))
    data = HANDLERS[event.type](item, event)
    return {"work_item_id": event.work_item_id, "round": item.round, **data}
