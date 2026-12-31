"""Webhook deliveries of GitLab, Bitbucket Cloud and Azure DevOps: verification and the mapping to a `Hook`.

Like the GitHub receiver (`git.webhooks`), a delivery is only a *prompt*: it says which merge request or commit to look at, and
`git.sync` reads the state back from the host's API. So the same signals result (`PrMerged`, `PrClosed`, `CiResult`) and a forged or
replayed delivery can at most cause one extra read. What each host sends, and what it maps to:

- GitLab (`X-Gitlab-Event`, header `X-Gitlab-Token` equal to the secret): `Merge Request Hook` with action merge, close, reopen, an
  update that moved the source branch (`oldrev`), approved or unapproved; `Pipeline Hook` (read CI for `object_attributes.sha`);
  `Note Hook` on a merge request (a comment by a person).
- Bitbucket Cloud (`X-Event-Key`, `X-Hub-Signature: sha256=<hmac of the body>`): `pullrequest:fulfilled` (merged), `rejected`
  (declined), `updated`, `approved`, `changes_request_created`, `comment_created`; `repo:commit_status_created` / `updated` (CI).
- Azure DevOps (service hook, basic auth, `eventType` in the body): `git.pullrequest.merged`, `git.pullrequest.updated`,
  `ms.vss-code.git-pullrequest-comment-event`; `build.complete` (CI).

Reviews: an approval or a comment is a step note; a "changes requested" on Bitbucket is a note too. A rework round from a review
stays GitHub-only (the other hosts do not say whether the reviewer is trusted), so `review_association` is never set here.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from aegis_sdlc.integrations.code_hosts.webhooks import SIGNATURE_PREFIX, Hook

GITLAB = "gitlab"
BITBUCKET = "bitbucket"
AZURE = "azure"
HOST_PROVIDERS = (GITLAB, BITBUCKET, AZURE)

_HEX = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_DELIVERY = re.compile(r"\{?[A-Za-z0-9-]{8,64}\}?")
_REVIEW_EVENT = "pull_request_review"
_GITLAB_MR_ACTIONS = {"merge": "closed", "close": "closed", "reopen": "reopened"}
_BITBUCKET_PR_EVENTS = {
    "pullrequest:fulfilled": "closed",
    "pullrequest:rejected": "closed",
    "pullrequest:updated": "synchronize",
}
_BITBUCKET_REVIEWS = {
    "pullrequest:approved": "approved",
    "pullrequest:changes_request_created": "changes_requested",
    "pullrequest:comment_created": "commented",
}
_BITBUCKET_CI = frozenset({"repo:commit_status_created", "repo:commit_status_updated"})
_AZURE_PR_EVENTS = {"git.pullrequest.merged": "closed", "git.pullrequest.updated": "synchronize"}
_AZURE_COMMENT = "ms.vss-code.git-pullrequest-comment-event"


def _equal(given: str | None, expected: str) -> bool:
    """Constant-time equality of two strings (a missing value fails through the same comparison)."""
    return hmac.compare_digest((given or "").encode(), expected.encode())


def verify_gitlab(secret: str, token: str | None) -> bool:
    """`X-Gitlab-Token` must equal the secret token configured on the webhook."""
    return _equal(token, secret)


def verify_bitbucket(secret: bytes, body: bytes, header: str | None) -> bool:
    """`X-Hub-Signature` (`sha256=<hex>`) is the HMAC-SHA256 of the exact raw body."""
    expected = SIGNATURE_PREFIX + hmac.new(secret, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest((header or "").encode(), expected.encode())


def verify_azure(user: str, password: str, authorization: str | None) -> bool:
    """Basic auth of the service hook: the user and the password must both match (both are always compared)."""
    given_user = given_password = ""
    scheme, _, encoded = (authorization or "").partition(" ")
    if scheme.lower() == "basic":
        try:
            decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            decoded = ""
        given_user, _, given_password = decoded.partition(":")
    user_ok = _equal(given_user, user)
    password_ok = _equal(given_password, password)
    return user_ok and password_ok


def delivery_id(provider: str, header: str | None, body: bytes) -> str:
    """The id a delivery is deduplicated by: the host's own delivery id when it sent a sane one, else a hash of the body.

    A retry of a delivery carries the same body, so the hash dedupes it too. The id is prefixed with the provider so the ids
    of different hosts cannot collide in the shared table.
    """
    candidate = (header or "").strip()
    if not _DELIVERY.fullmatch(candidate):
        candidate = hashlib.sha256(body).hexdigest()
    return f"{provider}:{candidate.strip('{}')}"


def _sha(value: object) -> str | None:
    return value if isinstance(value, str) and _HEX.fullmatch(value) else None


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _obj(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _gitlab_repository(payload: Mapping[str, Any]) -> str | None:
    path = _obj(payload.get("project")).get("path_with_namespace")
    return path if isinstance(path, str) and path.count("/") >= 1 else None


def _bitbucket_repository(payload: Mapping[str, Any]) -> str | None:
    name = _obj(payload.get("repository")).get("full_name")
    return name if isinstance(name, str) and name.count("/") == 1 else None


def _azure_organization(payload: Mapping[str, Any]) -> str | None:
    containers = _obj(payload.get("resourceContainers"))
    base = _text(_obj(containers.get("account")).get("baseUrl")) or _text(
        _obj(containers.get("collection")).get("baseUrl")
    )
    remote = _text(_obj(_obj(payload.get("resource")).get("repository")).get("remoteUrl"))
    for url in (base, remote):
        if url is None:
            continue
        parts = urlsplit(url)
        host = parts.hostname or ""
        segments = [s for s in parts.path.split("/") if s]
        if host == "dev.azure.com" and segments:
            return segments[0]
        if host.endswith(".visualstudio.com"):
            return host.split(".")[0]
    return None


def _azure_repository(payload: Mapping[str, Any]) -> str | None:
    repository = _obj(_obj(payload.get("resource")).get("repository"))
    name = _text(repository.get("name"))
    project = _text(_obj(repository.get("project")).get("name"))
    organization = _azure_organization(payload)
    if name is None or project is None or organization is None:
        return None
    return f"{organization}/{project}/{name}"


def repository_of(provider: str, payload: Mapping[str, Any]) -> str | None:
    """The repository a delivery is about, named as the service stores it (`group/project`, `workspace/repo`,
    `organization/project/repo`), or None when it names none."""
    if provider == GITLAB:
        return _gitlab_repository(payload)
    if provider == BITBUCKET:
        return _bitbucket_repository(payload)
    if provider == AZURE:
        return _azure_repository(payload)
    return None


def _gitlab(event: str, payload: Mapping[str, Any]) -> Hook | None:
    repository = _gitlab_repository(payload)
    if repository is None:
        return None
    user = _obj(payload.get("user"))
    sender = _text(user.get("username"))
    attributes = _obj(payload.get("object_attributes"))
    if event == "Pipeline Hook":
        sha = _sha(attributes.get("sha"))
        status = str(attributes.get("status", ""))
        return Hook("pipeline", status, repository, sender, head_sha=sha, provider=GITLAB) if sha else None
    if event == "Merge Request Hook":
        number = attributes.get("iid")
        if not isinstance(number, int):
            return None
        action = str(attributes.get("action", ""))
        if action in _GITLAB_MR_ACTIONS:
            return Hook(
                "merge_request",
                _GITLAB_MR_ACTIONS[action],
                repository,
                sender,
                pr_number=number,
                provider=GITLAB,
            )
        if action == "update" and "oldrev" in attributes:
            return Hook("merge_request", "synchronize", repository, sender, pr_number=number, provider=GITLAB)
        if action in ("approved", "unapproved"):
            return Hook(
                _REVIEW_EVENT,
                action,
                repository,
                sender,
                pr_number=number,
                review_state="approved" if action == "approved" else "commented",
                review_body="",
                provider=GITLAB,
            )
        return None
    if event == "Note Hook" and attributes.get("noteable_type") == "MergeRequest":
        number = _obj(payload.get("merge_request")).get("iid")
        if not isinstance(number, int) or attributes.get("system") or user.get("bot"):
            return None
        return Hook(
            _REVIEW_EVENT,
            "submitted",
            repository,
            sender,
            pr_number=number,
            review_state="commented",
            review_body=str(attributes.get("note") or ""),
            provider=GITLAB,
        )
    return None


def _bitbucket(event: str, payload: Mapping[str, Any]) -> Hook | None:
    repository = _bitbucket_repository(payload)
    if repository is None:
        return None
    actor = _obj(payload.get("actor"))
    sender = _text(actor.get("nickname")) or _text(actor.get("display_name"))
    if event in _BITBUCKET_CI:
        status = _obj(payload.get("commit_status"))
        sha = _sha(_obj(status.get("commit")).get("hash"))
        state = str(status.get("state", ""))
        return (
            Hook("commit_status", state, repository, sender, head_sha=sha, provider=BITBUCKET)
            if sha
            else None
        )
    number = _obj(payload.get("pullrequest")).get("id")
    if not isinstance(number, int):
        return None
    if event in _BITBUCKET_PR_EVENTS:
        return Hook(
            "pull_request",
            _BITBUCKET_PR_EVENTS[event],
            repository,
            sender,
            pr_number=number,
            provider=BITBUCKET,
        )
    if event in _BITBUCKET_REVIEWS:
        comment = _obj(payload.get("comment"))
        return Hook(
            _REVIEW_EVENT,
            "submitted",
            repository,
            sender,
            pr_number=number,
            review_state=_BITBUCKET_REVIEWS[event],
            review_body=str(_obj(comment.get("content")).get("raw") or ""),
            provider=BITBUCKET,
        )
    return None


def _azure(payload: Mapping[str, Any]) -> Hook | None:
    repository = _azure_repository(payload)
    if repository is None:
        return None
    event = str(payload.get("eventType", ""))
    resource = _obj(payload.get("resource"))
    if event == "build.complete":
        trigger = _obj(resource.get("triggerInfo"))
        sha = _sha(trigger.get("pr.sourceSha")) or _sha(resource.get("sourceVersion"))
        result = str(resource.get("result", ""))
        return Hook("build", result, repository, None, head_sha=sha, provider=AZURE) if sha else None
    pull = _obj(resource.get("pullRequest")) if event == _AZURE_COMMENT else resource
    number = pull.get("pullRequestId")
    if not isinstance(number, int):
        return None
    if event in _AZURE_PR_EVENTS:
        closer = _text(_obj(pull.get("closedBy")).get("uniqueName"))
        return Hook(
            "pull_request", _AZURE_PR_EVENTS[event], repository, closer, pr_number=number, provider=AZURE
        )
    if event == _AZURE_COMMENT:
        comment = _obj(resource.get("comment"))
        if comment.get("commentType") not in (None, "text"):
            return None
        return Hook(
            _REVIEW_EVENT,
            "submitted",
            repository,
            _text(_obj(comment.get("author")).get("uniqueName")),
            pr_number=number,
            review_state="commented",
            review_body=str(comment.get("content") or ""),
            provider=AZURE,
        )
    return None


def parse_hook(provider: str, event: str, payload: Mapping[str, Any]) -> Hook | None:
    """Map a verified delivery to what to look at, or None when the service does nothing for it.

    Args:
        provider: `gitlab`, `bitbucket` or `azure`.
        event: GitLab's `X-Gitlab-Event`, Bitbucket's `X-Event-Key`; ignored for Azure DevOps (the body has `eventType`).
        payload: The parsed JSON body.
    """
    if provider == GITLAB:
        return _gitlab(event, payload)
    if provider == BITBUCKET:
        return _bitbucket(event, payload)
    if provider == AZURE:
        return _azure(payload)
    return None
