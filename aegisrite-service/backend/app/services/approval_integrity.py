"""A decided approval carries a seal only Aegis can make, so a row edited in the database
alone is never taken as a person's yes.

The executor's last check before a call is the approval's state in PostgreSQL. Whoever can
write to that database (stolen credentials, a network attacker on an unencrypted link) could
set a pending approval to approved. So when an approval is decided, `seal` stores an
HMAC-SHA256 over the decision and over exactly what the person agreed to, and the executor
calls `check` before it treats the approval as approved.

The key is not in the database: it is derived (HKDF-SHA256, a fixed label) from the integrations
key file INTEGRATION_KEYS_FILE, which lives next to .env, so a copy of the database or a
database write cannot make a valid seal. Losing the key file means approvals decided before
can no longer be verified, and so do not run; a person asks again.

An approved approval with no seal (decided before the seal existed) is not executable: it
fails the check as `approval_unsigned`.
"""

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from app.core.config import settings
from app.models.approval import Approval

# Changing the label or the fields below changes every seal, so a new version is a new label.
KEY_LABEL = b"aegis/approval-decision/v1"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

UNSIGNED = "approval_unsigned"
INVALID = "approval_seal_invalid"
KEY_UNAVAILABLE = "approval_key_unavailable"

# Said on the timeline and in the audit when the check fails.
MESSAGES = {
    UNSIGNED: "The approval has no seal (it was decided before seals existed): "
    "it does not run; ask for approval again",
    INVALID: "The approval's seal does not match what is in the database: "
    "it may have been changed outside Aegis, so it does not run",
    KEY_UNAVAILABLE: "The key that seals approvals can't be read: the approval is held",
}


class ApprovalKeyUnavailableError(RuntimeError):
    """The integrations key file is missing or empty: decisions can't be sealed or checked."""


@lru_cache(maxsize=1)
def approval_key() -> bytes:
    """The sealing key, derived from the integrations key file (never from the database)."""
    try:
        material = Path(settings.integration_keys_file).read_bytes().strip()
    except OSError as exc:
        raise ApprovalKeyUnavailableError(
            f"INTEGRATION_KEYS_FILE can't be read ({settings.integration_keys_file})"
        ) from exc
    if not material:
        raise ApprovalKeyUnavailableError("INTEGRATION_KEYS_FILE is empty")
    return derive_key(material)


def derive_key(material: bytes) -> bytes:
    """The 32-byte sealing key for the key file's content (HKDF-SHA256, fixed label)."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=KEY_LABEL).derive(material)


def _micros(value: datetime | None) -> int | None:
    if value is None:
        return None
    return (value.astimezone(UTC) - EPOCH) // timedelta(microseconds=1)


def _content(approval: Approval) -> dict[str, Any]:
    """The decision and everything the approver agreed to: the whole plan, not just step one."""
    return {
        "id": str(approval.id),
        "incident_id": str(approval.incident_id),
        "decision_id": str(approval.decision_id),
        "product": approval.product,
        "environment": approval.environment,
        "action_code": approval.action_code,
        "entity": approval.entity,
        "parameters": approval.parameters,
        "preview": approval.preview,
        "plan": approval.plan,
        "state": approval.state,
        "decided_by": approval.decided_by,
        "decided_at": _micros(approval.decided_at),
        "decision_reason": approval.decision_reason,
    }


def _mac(approval: Approval) -> str:
    body = json.dumps(_content(approval), sort_keys=True, separators=(",", ":"), default=str)
    return hmac.new(approval_key(), body.encode("utf-8"), hashlib.sha256).hexdigest()


def seal(approval: Approval) -> None:
    """Store the seal of a decision just made (state, decided_by, decided_at already set).

    Raises:
        ApprovalKeyUnavailableError: there is no key, so nothing is recorded as decided.
    """
    approval.decision_mac = _mac(approval)


def check(approval: Approval) -> str | None:
    """None when the approval's seal is valid; otherwise why it can't be trusted (UNSIGNED,
    INVALID or KEY_UNAVAILABLE). Anything but None means: do not run."""
    if not approval.decision_mac:
        return UNSIGNED
    try:
        expected = _mac(approval)
    except ApprovalKeyUnavailableError:
        return KEY_UNAVAILABLE
    return None if hmac.compare_digest(expected, approval.decision_mac) else INVALID
