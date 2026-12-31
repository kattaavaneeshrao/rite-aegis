"""GitHub webhook deliveries: signature check and the mapping of an event to what the service looks at.

Subscribed events (see the "GitHub App" section of the service README): `check_run`, `check_suite`, `status`, `pull_request`
and `pull_request_review`. The mapping is deliberately thin: the payload only says *which* commit or pull request to look at;
the state itself is read back from the GitHub API (`git.sync`), never taken from the payload.
"""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

SIGNATURE_PREFIX = "sha256="
HANDLED_EVENTS = frozenset({"check_run", "check_suite", "status", "pull_request", "pull_request_review"})
# pull_request actions that can change what the service does; the rest (labeled, edited, ...) are ignored
_PULL_ACTIONS = frozenset({"closed", "reopened", "synchronize"})
_REVIEW_ACTIONS = frozenset({"submitted"})
_CHECK_ACTIONS = frozenset({"created", "completed", "rerequested", "requested", "in_progress"})
_SHA_LEN = (40, 64)


def verify_signature(secret: bytes, body: bytes, header: str | None) -> bool:
    """Check `X-Hub-Signature-256` over the exact raw body, in constant time.

    Args:
        secret: The webhook secret.
        body: The request body as received (before any parsing).
        header: The header value, `sha256=<hex>`.
    """
    expected = SIGNATURE_PREFIX + hmac.new(secret, body, hashlib.sha256).hexdigest()
    # compare even a missing or malformed header, so every failure takes the same path
    return hmac.compare_digest((header or "").encode(), expected.encode())


@dataclass(frozen=True)
class Hook:
    """What a delivery asks us to look at. Either `head_sha` (CI events) or `pr_number` (pull request events) is set."""

    event: str
    action: str
    repository: str
    sender: str | None = None
    head_sha: str | None = None
    pr_number: int | None = None
    review_state: str | None = None
    review_body: str | None = None
    review_association: str | None = None
    # the review's id, so a decision can re-read the review from the host instead of trusting the queued payload
    review_id: int | None = None
    # the code host that sent it; `git.host_webhooks` builds the hooks of the other three
    provider: str = "github"


def repository_of(payload: Mapping[str, Any]) -> str | None:
    """The `owner/name` a delivery is about, or None when it names none."""
    full_name = (payload.get("repository") or {}).get("full_name")
    return full_name if isinstance(full_name, str) and full_name.count("/") == 1 else None


def installation_of(payload: Mapping[str, Any]) -> int | None:
    """The installation id a delivery came through, if it says."""
    value = (payload.get("installation") or {}).get("id")
    return value if isinstance(value, int) else None


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _sha(value: object) -> str | None:
    return (
        value
        if isinstance(value, str) and len(value) in _SHA_LEN and all(c in "0123456789abcdef" for c in value)
        else None
    )


def parse_hook(event: str, payload: Mapping[str, Any]) -> Hook | None:
    """Map a delivery to what to look at, or None when the service does nothing for it.

    Mapping, by event:

    - `check_run`, `check_suite`, `status`: read CI for the commit named (`check_run.head_sha`, `check_suite.head_sha`,
      `sha`). Whether that commit is any item's current head is decided later (a result for another commit is stale).
      Maps to `ci_running`, `ci_green` or `ci_red` notes and, on a result, a `CiResult` signal.
    - `pull_request` `closed`: a merge becomes `PrMerged` (event `merged`), a close without merge `PrClosed` (event `closed`).
      `synchronize` and `reopened` make the service re-read the branch (someone else pushed, or it was reopened).
    - `pull_request_review` `submitted`: noted as `in_review` or `changes_requested`; optionally starts a rework round.
    """
    repository = repository_of(payload)
    if repository is None or event not in HANDLED_EVENTS:
        return None
    action = str(payload.get("action", ""))
    sender = (payload.get("sender") or {}).get("login")
    sender = sender if isinstance(sender, str) else None
    if event == "check_run":
        sha = _sha((payload.get("check_run") or {}).get("head_sha"))
        return (
            Hook(event, action, repository, sender, head_sha=sha)
            if sha and action in _CHECK_ACTIONS
            else None
        )
    if event == "check_suite":
        sha = _sha((payload.get("check_suite") or {}).get("head_sha"))
        return (
            Hook(event, action, repository, sender, head_sha=sha)
            if sha and action in _CHECK_ACTIONS
            else None
        )
    if event == "status":
        sha = _sha(payload.get("sha"))
        return (
            Hook(event, action or str(payload.get("state", "")), repository, sender, head_sha=sha)
            if sha
            else None
        )
    number = (payload.get("pull_request") or {}).get("number")
    if not isinstance(number, int):
        return None
    if event == "pull_request":
        return Hook(event, action, repository, sender, pr_number=number) if action in _PULL_ACTIONS else None
    review = payload.get("review") or {}
    if action not in _REVIEW_ACTIONS:
        return None
    return Hook(
        event,
        action,
        repository,
        (review.get("user") or {}).get("login") or sender,
        pr_number=number,
        review_state=str(review.get("state", "")).lower(),
        review_body=str(review.get("body") or ""),
        review_association=str(review.get("author_association") or ""),
        review_id=_int(review.get("id")),
    )
