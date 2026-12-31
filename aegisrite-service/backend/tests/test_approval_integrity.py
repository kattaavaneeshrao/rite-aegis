"""The approval seal, without a database."""

import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.models.approval import Approval
from app.services import approval_integrity as integrity


def _approval(**changes: object) -> Approval:
    now = datetime(2026, 12, 1, 10, 0, 0, 123456, tzinfo=UTC)
    fields: dict[str, object] = {
        "id": uuid.uuid4(),
        "incident_id": uuid.uuid4(),
        "decision_id": uuid.uuid4(),
        "product": "RITESYNC",
        "environment": "LOCAL_STACK",
        "action_code": "A01",
        "entity": "STG_O2C_ORDERS",
        "parameters": {"table": "STG_O2C_ORDERS"},
        "preview": {"method": "POST"},
        "plan": [{"code": "A01", "parameters": {"table": "STG_O2C_ORDERS"}}],
        "state": "approved",
        "decided_by": "admin@aegis.test",
        "decided_at": now,
        "decision_reason": "Checked the table",
    }
    return Approval(**(fields | changes))


def test_a_sealed_decision_checks_out() -> None:
    approval = _approval()
    integrity.seal(approval)
    assert integrity.check(approval) is None


def test_the_same_instant_in_another_zone_still_checks() -> None:
    approval = _approval()
    integrity.seal(approval)
    approval.decided_at = approval.decided_at.astimezone(  # type: ignore[union-attr]
        timezone(timedelta(hours=5, minutes=30))
    )
    assert integrity.check(approval) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("state", "rejected"),
        ("decided_by", "x@evil.test"),
        ("parameters", {"table": "OTHER"}),
        ("plan", []),
        ("action_code", "A02"),
        ("decided_at", datetime(2026, 12, 1, 10, 0, 1, tzinfo=UTC)),
    ],
)
def test_a_changed_field_breaks_the_seal(field: str, value: object) -> None:
    approval = _approval()
    integrity.seal(approval)
    setattr(approval, field, value)
    assert integrity.check(approval) == integrity.INVALID


def test_no_seal_is_unsigned() -> None:
    assert integrity.check(_approval()) == integrity.UNSIGNED


def test_without_the_key_nothing_is_sealed_or_trusted(monkeypatch: pytest.MonkeyPatch) -> None:
    approval = _approval()
    integrity.seal(approval)

    def lost() -> bytes:
        raise integrity.ApprovalKeyUnavailableError("gone")

    monkeypatch.setattr(integrity, "approval_key", lost)
    assert integrity.check(approval) == integrity.KEY_UNAVAILABLE
    with pytest.raises(integrity.ApprovalKeyUnavailableError):
        integrity.seal(approval)


def test_the_key_is_derived_from_the_key_file_content() -> None:
    one = integrity.derive_key(b"first-key-material")
    assert len(one) == 32
    assert one == integrity.derive_key(b"first-key-material")
    assert one != integrity.derive_key(b"second-key-material")
    assert one != b"first-key-material"[:32]
