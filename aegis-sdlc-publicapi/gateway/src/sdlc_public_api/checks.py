"""Step 1 checks for `POST /v1/work-items`: allow-list, second-person approval and the daily PR limit; the per-caller
rate limit; and what the gateway remembers of each work item (its repository) for the checks on later actions.

Each failure is a `CheckFailure` carrying the HTTP status and the stable error code the caller sees.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError
from redis.asyncio import Redis

from sdlc_public_api.allowlist import AllowList, AllowListUnavailableError, repository_key
from sdlc_public_api.jws import make_token
from sdlc_public_api.keys import Signer

logger = logging.getLogger(__name__)

_APPROVAL_ID = re.compile(r"^[A-Za-z0-9._:-]+$")
_DAILY_COUNTER_TTL_SECONDS = 2 * 24 * 3600
# how long an approval stays used up (long: an approval is never meant to start a second work item)
_APPROVAL_TTL_SECONDS = 400 * 24 * 3600
# how long the gateway remembers which repository a work item is for
_ITEM_TTL_SECONDS = 180 * 24 * 3600


class CheckFailure(Exception):
    """A Step 1 check refused the request. `status` is 422 for a policy refusal, 503 if we could not check."""

    def __init__(self, code: str, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class _Repository(BaseModel):
    model_config = ConfigDict(extra="ignore")
    host: str
    owner: str
    name: str


class WorkItemFields(BaseModel):
    """The fields of the work item request the checks need; everything else is left to the SDLC service."""

    model_config = ConfigDict(extra="ignore")
    incident_id: str
    approval_id: str
    approver: str
    requester: str
    repository: _Repository
    # what the approval has to be bound to (the Coder's instructions are `acceptance_check`)
    base_branch: str
    plan_id: str
    diagnosis_id: str
    acceptance_check: str
    environment: str | None = None

    @property
    def repository_key(self) -> str:
        """`host/owner/name`, lower-cased, the form used for the allow-list and the counter."""
        repo = self.repository
        return repository_key(repo.host, repo.owner, repo.name)


class RepositoryFields(BaseModel):
    """The repository named in a `/v1/repositories/*` request; everything else is left to the SDLC service."""

    model_config = ConfigDict(extra="ignore")
    host: str
    owner: str
    name: str
    environment: str | None = None

    @property
    def key(self) -> str:
        """`host/owner/name`, normalised, the form used for the allow-list."""
        return repository_key(self.host, self.owner, self.name)


def parse_repository(raw: bytes) -> RepositoryFields | None:
    """The repository a `/v1/repositories/*` body names, or None when it does not (the SDLC service answers 422)."""
    try:
        return RepositoryFields.model_validate_json(raw)
    except ValidationError:
        return None


def parse_work_item(raw: bytes) -> WorkItemFields:
    """Read the fields the checks need from the raw request body.

    Raises:
        CheckFailure: `invalid_request` if the body is not a JSON object with those fields.
    """
    try:
        return WorkItemFields.model_validate_json(raw)
    except ValidationError as exc:
        raise CheckFailure("invalid_request", "Request body is not a valid work item request") from exc


async def check_repository_allowed(fields: WorkItemFields, allow_list: AllowList, client_id: str) -> None:
    """Refuse a repository that is not in the client's allow-list (no file and nothing registered means none is allowed).

    Raises:
        CheckFailure: `repository_not_allowed` (422), or `allow_list_unavailable` (503) if Redis cannot be read.
    """
    try:
        allowed = await allow_list.allowed(client_id)
    except AllowListUnavailableError as exc:
        raise CheckFailure("allow_list_unavailable", "Allowed repositories could not be checked", 503) from exc
    if fields.repository_key not in allowed:
        raise CheckFailure("repository_not_allowed", "Repository is not allowed for this client")


def check_distinct_people(fields: WorkItemFields) -> None:
    """Refuse a request approved by the person who raised it."""
    if fields.approver.strip().casefold() == fields.requester.strip().casefold():
        raise CheckFailure("approver_is_requester", "Approver and requester must be different people")


def _same_person(left: object, right: str) -> bool:
    return isinstance(left, str) and left.strip().casefold() == right.strip().casefold()


def _unverifiable() -> CheckFailure:
    return CheckFailure("approval_unverifiable", "Approval could not be verified", 503)


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _approved_matches(data: dict[str, Any], fields: WorkItemFields) -> bool:
    """Whether what Aegis says was approved is what this request asks for.

    Raises:
        CheckFailure: `approval_unverifiable` (503) when Aegis's answer lacks the facts of what was approved.
    """
    repository = data.get("repository")
    approved = (
        _text(repository.get("host")) if isinstance(repository, dict) else None,
        _text(repository.get("owner")) if isinstance(repository, dict) else None,
        _text(repository.get("name")) if isinstance(repository, dict) else None,
        _text(data.get("base_branch")),
        _text(data.get("plan_id")),
        _text(data.get("diagnosis_id")),
        _text(data.get("environment")),
        _text(data.get("acceptance_check_sha256")),
    )
    if any(value is None for value in approved):
        raise _unverifiable()
    host, owner, name, base_branch, plan_id, diagnosis_id, environment, digest = approved
    asked = fields.repository
    return (
        (host or "").casefold() == asked.host.casefold()
        and (owner or "").casefold() == asked.owner.casefold()
        and (name or "").casefold() == asked.name.casefold()
        and base_branch == fields.base_branch
        and plan_id == fields.plan_id
        and diagnosis_id == fields.diagnosis_id
        and environment == (fields.environment or "")
        and digest == acceptance_check_digest(fields.acceptance_check)
    )


def acceptance_check_digest(text: str) -> str:
    """The hex SHA-256 of the acceptance check's UTF-8 text, the form Aegis states what it approved in."""
    return hashlib.sha256(text.encode()).hexdigest()


async def check_approval(
    fields: WorkItemFields,
    *,
    http: httpx.AsyncClient,
    signer: Signer,
    service_id: str,
    aegis_client_id: str,
    aegis_base_url: str,
    lifetime: int,
) -> None:
    """Ask Aegis whether the approval is in its ledger and matches this request.

    Raises:
        CheckFailure: `approval_not_recorded` (422), `approval_mismatch` (422: the approval is for another
            repository, branch, plan, diagnosis, environment or acceptance check) or `approval_unverifiable` (503).
    """
    not_recorded = CheckFailure("approval_not_recorded", "Approval is not recorded for this request")
    approval_id = fields.approval_id
    if not _APPROVAL_ID.fullmatch(approval_id) or approval_id in {".", ".."}:
        raise not_recorded
    token, _ = make_token(signer, iss=service_id, aud=aegis_client_id, body=b"", lifetime=lifetime)
    url = f"{aegis_base_url.rstrip('/')}/api/v1/sdlc/approvals/{quote(approval_id, safe='')}"
    try:
        response = await http.get(url, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise _unverifiable() from exc
    if response.status_code == 404:
        raise not_recorded
    if not response.is_success:
        raise _unverifiable()
    try:
        envelope: Any = response.json()
    except ValueError as exc:
        raise _unverifiable() from exc
    data = envelope.get("data") if isinstance(envelope, dict) else None
    if not isinstance(data, dict):
        raise _unverifiable()
    if data.get("recorded_in_ledger") is not True:
        raise not_recorded
    if (
        data.get("approval_id") != approval_id
        or data.get("incident_id") != fields.incident_id
        or not _same_person(data.get("approver"), fields.approver)
        or not _same_person(data.get("requester"), fields.requester)
    ):
        raise not_recorded
    if not _approved_matches(data, fields):
        raise CheckFailure("approval_mismatch", "Approval was given for a different change than this request asks for")


def _approval_key(client_id: str, approval_id: str) -> str:
    return f"approval:{client_id}:{approval_id}"


async def claim_approval(redis: Redis, client_id: str, approval_id: str, idempotency_key: str) -> str | None:
    """Use up an approval for the request carrying `idempotency_key`; return the key to give back, or None.

    One approval starts one work item. The first request to reach here takes it (SET NX, with a long expiry). The
    same Idempotency-Key may come again (a retry after a lost answer) and is let through, since the SDLC service
    answers it with the original item; any other key is refused. None is returned for such a retry: it holds nothing
    to give back.

    Raises:
        CheckFailure: `approval_already_used` (409), or `store_unavailable` (503) if Redis cannot be used.
    """
    key = _approval_key(client_id, approval_id)
    try:
        if await redis.set(key, idempotency_key, nx=True, ex=_APPROVAL_TTL_SECONDS):
            return key
        holder = await redis.get(key)
    except Exception as exc:
        logger.error("approval marker unusable: %s", type(exc).__name__)
        raise CheckFailure("store_unavailable", "Approval could not be checked", 503) from exc
    held = holder.decode() if isinstance(holder, bytes) else holder
    if idempotency_key and held == idempotency_key:
        return None
    raise CheckFailure("approval_already_used", "This approval already started a work item", 409)


async def release_approval(redis: Redis, key: str, idempotency_key: str) -> None:
    """Give an approval back when no work item came of the request (a refusal or a failure of the SDLC service)."""
    try:
        holder = await redis.get(key)
        if (holder.decode() if isinstance(holder, bytes) else holder) == idempotency_key:
            await redis.delete(key)
    except Exception:
        # staying used up errs on the safe side; the SDLC service allows an approval once too
        logger.exception("could not give back an approval")


def _counter_key(client_id: str, repository_key: str) -> str:
    return f"prlimit:{client_id}:{repository_key}:{datetime.now(UTC).strftime('%Y-%m-%d')}"


async def reserve_daily_slot(redis: Redis, client_id: str, repository_key: str, limit: int) -> str:
    """Take one of today's `limit` new-item slots for the repository, atomically, and return the counter's key.

    Two requests at the same moment cannot both take the last slot: the counter is raised first and the request is
    refused when that went past the limit. Give the slot back (`release_daily_slot`) when no new item was created.

    Raises:
        CheckFailure: `daily_limit_reached` (422), or `limit_unavailable` (503) if Redis cannot be used.
    """
    key = _counter_key(client_id, repository_key)
    try:
        async with redis.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, _DAILY_COUNTER_TTL_SECONDS)
            count, _ = await pipe.execute()
    except Exception as exc:
        logger.error("daily limit counter unusable: %s", type(exc).__name__)
        raise CheckFailure("limit_unavailable", "Daily limit could not be checked", 503) from exc
    if int(count) > limit:
        await release_daily_slot(redis, key)
        raise CheckFailure("daily_limit_reached", "Daily pull request limit reached for this repository")
    return key


async def release_daily_slot(redis: Redis, key: str) -> None:
    """Give back a slot `reserve_daily_slot` took (the request created no new item)."""
    try:
        await redis.decr(key)
    except Exception:
        # one slot lost for the day errs on the safe side; it must not turn the answer into an error
        logger.exception("could not give back a daily limit slot")


async def check_rate(redis: Redis, caller: str, limit: int, now: float | None = None) -> None:
    """Refuse a caller's request past `limit` in the current minute.

    Raises:
        CheckFailure: `rate_limited` (429), or `store_unavailable` (503) if Redis cannot be used.
    """
    minute = int((time.time() if now is None else now) // 60)
    key = f"rate:{caller}:{minute}"
    try:
        await redis.set(key, 0, nx=True, ex=120)
        count = await redis.incr(key)
    except Exception as exc:
        logger.error("rate counter unusable: %s", type(exc).__name__)
        raise CheckFailure("store_unavailable", "Request could not be admitted", 503) from exc
    if int(count) > limit:
        raise CheckFailure("rate_limited", "Too many requests: try again in a minute", 429)


def _item_key(client_id: str, item_id: str) -> str:
    return f"item:{client_id}:{item_id}"


async def remember_item(redis: Redis, client_id: str, item_id: str, repository_key: str) -> None:
    """Keep which repository a new work item is for, for the checks on its later actions (best effort)."""
    try:
        await redis.set(_item_key(client_id, item_id), repository_key, ex=_ITEM_TTL_SECONDS)
    except Exception:
        logger.exception("could not remember a work item's repository")


async def remembered_repository(redis: Redis, client_id: str, item_id: str) -> str | None:
    """The `host/owner/name` a work item was created for, if the gateway kept it.

    Raises:
        CheckFailure: `allow_list_unavailable` (503) if Redis cannot be read.
    """
    try:
        value = await redis.get(_item_key(client_id, item_id))
    except Exception as exc:
        raise CheckFailure("allow_list_unavailable", "Allowed repositories could not be checked", 503) from exc
    return None if value is None else (value.decode() if isinstance(value, bytes) else str(value))


async def check_item_repository_allowed(
    allow_list: AllowList, client_id: str, repository_key: str | None, full_name: str | None
) -> None:
    """Refuse an action on a work item whose repository the client no longer may use.

    `repository_key` is the exact `host/owner/name` (when the gateway kept it); else `full_name` (`owner/name`, from
    the SDLC service) is matched against the allowed repositories of any host.

    Raises:
        CheckFailure: `repository_not_allowed` (409), or `allow_list_unavailable` (503) if Redis cannot be read.
    """
    try:
        allowed = await allow_list.allowed(client_id)
    except AllowListUnavailableError as exc:
        raise CheckFailure("allow_list_unavailable", "Allowed repositories could not be checked", 503) from exc
    if repository_key is not None:
        if repository_key in allowed:
            return
    elif full_name is not None:
        wanted = full_name.strip().lower()
        if any(entry.split("/", 1)[-1] == wanted for entry in allowed):
            return
    raise CheckFailure("repository_not_allowed", "The work item's repository is no longer allowed for this client", 409)
