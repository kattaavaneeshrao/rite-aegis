import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.schemas.incident import DecisionRead, DetectionEventIn, IncidentRead
from app.workflows import lifecycle


def test_workflow_id_is_deterministic_per_grouping_key() -> None:
    first = lifecycle.incident_workflow_id("RITESYNC", "LOCAL_STACK", "F01", "STG_O2C_ORDERS")
    again = lifecycle.incident_workflow_id("RITESYNC", "LOCAL_STACK", "F01", "STG_O2C_ORDERS")
    other_table = lifecycle.incident_workflow_id("RITESYNC", "LOCAL_STACK", "F01", "STG_AR")
    assert first == again == "incident:RITESYNC:LOCAL_STACK:F01:STG_O2C_ORDERS"
    assert other_table != first


@pytest.mark.parametrize(
    ("outcome", "reason", "wait"),
    [
        ("SHADOW", "shadow", None),
        ("RUN", "all_checks_passed", None),
        ("HOLD", "killswitch", lifecycle.WAIT_KILLSWITCH),
        ("HOLD", "agent_paused", lifecycle.WAIT_AGENT),
        ("HOLD", "security_hold", lifecycle.WAIT_SECURITY_HOLD),
        ("HOLD", "killswitch_unreadable", lifecycle.WAIT_RETRY),
        ("HOLD", "policy_unavailable", lifecycle.WAIT_RETRY),
        ("HOLD", "invalid_input", lifecycle.WAIT_RETRY),
    ],
)
def test_holds_wait_for_their_release_or_retry(outcome: str, reason: str, wait: str | None) -> None:
    assert lifecycle.wait_for(outcome, reason) == wait


def test_nothing_executes_so_anything_not_held_is_logged_only() -> None:
    assert lifecycle.incident_state_for("HOLD") == "HELD"
    for outcome in ("SHADOW", "RUN", "NEEDS_APPROVAL", "NO_ACTION"):
        assert lifecycle.incident_state_for(outcome) == "LOGGED_ONLY"


@pytest.mark.parametrize(
    ("outcome", "would_be", "expected"),
    [
        ("SHADOW", "RUN", "would_run"),
        ("SHADOW", "NEEDS_APPROVAL", "would_request_approval"),
        ("SHADOW", "NO_ACTION", "no_automatic_action"),
        ("HOLD", None, "held"),
        ("NO_ACTION", None, "no_automatic_action"),
    ],
)
def test_outcome_says_what_would_have_happened(
    outcome: str, would_be: str | None, expected: str
) -> None:
    assert lifecycle.incident_outcome_for(outcome, would_be) == expected


def test_retries_back_off_then_repeat_the_longest_delay() -> None:
    delays = [lifecycle.recheck_delay_seconds(lifecycle.WAIT_RETRY, n) for n in range(1, 7)]
    assert delays == [60, 120, 300, 900, 900, 900]
    assert lifecycle.recheck_delay_seconds(lifecycle.WAIT_KILLSWITCH, 1) == 900


def test_detection_needs_a_plain_entity() -> None:
    def event(**entity: str) -> DetectionEventIn:
        return DetectionEventIn.model_validate(
            {
                "event_id": "evt-1",
                "rule_id": "F01",
                "product": "RITESYNC",
                "environment": "STALLION_PROD",
                "summary": "Lock on a staging table",
                **entity,
            }
        )

    assert event(entity="STG_O2C_ORDERS").entity == "STG_O2C_ORDERS"
    for bad in ("", "has space", "a:b", "x" * 129):
        with pytest.raises(ValidationError):
            event(entity=bad)
    with pytest.raises(ValidationError):
        event()


def test_duration_runs_from_first_seen_to_closed() -> None:
    first_seen = datetime(2026, 10, 20, 9, 0, tzinfo=UTC)
    incident = SimpleNamespace(
        id=uuid.uuid4(),
        incident_key="INC-F01-1",
        source_event_id="evt-1",
        rule_id="F01",
        product="RITESYNC",
        environment="LOCAL_STACK",
        entity="STG_O2C_ORDERS",
        title="Extraction delay / table lock on STG_O2C_ORDERS",
        summary="Lock",
        priority="HIGH",
        tier="auto",
        status="CLOSED",
        outcome="would_run",
        close_reason="fault_cleared",
        diagnostic_pack={},
        detection_count=2,
        first_seen_at=first_seen,
        last_seen_at=first_seen,
        closed_at=first_seen + timedelta(minutes=17),
        created_at=first_seen,
        updated_at=first_seen,
    )
    assert IncidentRead.model_validate(incident, from_attributes=True).duration_seconds == 1020


def test_decision_read_nests_the_would_be_result() -> None:
    row = SimpleNamespace(
        id=uuid.uuid4(),
        decision_seq=1,
        agent_key="planning",
        action_code="A01",
        entity="STG_O2C_ORDERS",
        phase="proposal",
        outcome="SHADOW",
        check_no=4,
        reason="shadow",
        would_be_outcome="RUN",
        would_be_check=10,
        would_be_reason="all_checks_passed",
        policy_version="2026.10.1",
        input={},
        input_digest="0" * 64,
        evaluated_at=datetime.now(UTC),
        latency_ms=3,
        fit=None,
        plan_kind="action_plan",
        code_change=None,
        no_plan_reason=None,
        fit_score=None,
        tier="auto",
        round=1,
        instruction=None,
    )
    read = DecisionRead.from_row(row)
    assert read.would_be is not None
    assert (read.would_be.outcome, read.would_be.check) == ("RUN", 10)
    not_shadow = SimpleNamespace(**{**vars(row), "would_be_outcome": None})
    assert DecisionRead.from_row(not_shadow).would_be is None


@pytest.mark.parametrize("missing", ["product", "rule_id"])
def test_a_detection_must_name_its_product_and_rule(missing: str) -> None:
    """Aegis monitors many applications (G37): nothing defaults to RiteSync or to F01."""
    body = {
        "event_id": "evt-1",
        "rule_id": "F01",
        "product": "RITESYNC",
        "entity": "STG_O2C_ORDERS",
        "summary": "Lock on a staging table",
    }
    body.pop(missing)
    with pytest.raises(ValidationError, match=missing):
        DetectionEventIn.model_validate(body)
