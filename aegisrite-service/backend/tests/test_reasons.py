"""Every person's reason is stripped before its length is checked (review S1-01, S1-02): "   "
is refused by the API, not by a database check inside a workflow that retries it for ever."""

import pytest
from pydantic import BaseModel, ValidationError

from app.schemas.agent import ReasonIn
from app.schemas.approval import ApprovalDecisionIn
from app.schemas.incident import (
    CloseIncidentIn,
    ConfirmIncidentIn,
    DismissIncidentIn,
    ManualIn,
    ReproposeIn,
)
from app.schemas.solution import ProposeSolutionIn

REQUIRED: list[tuple[type[BaseModel], dict[str, object]]] = [
    (ApprovalDecisionIn, {}),
    (ReasonIn, {}),
    (CloseIncidentIn, {}),
    (DismissIncidentIn, {}),
    (ReproposeIn, {}),
    (ManualIn, {}),
    (ProposeSolutionIn, {"version": 1}),
]


@pytest.mark.parametrize(("schema", "extra"), REQUIRED, ids=[s.__name__ for s, _ in REQUIRED])
@pytest.mark.parametrize("reason", ["", "   ", "ab ", "\t\n", "x" * 501])
def test_a_blank_short_or_overlong_reason_is_refused(
    schema: type[BaseModel], extra: dict[str, object], reason: str
) -> None:
    with pytest.raises(ValidationError):
        schema(reason=reason, **extra)


@pytest.mark.parametrize(("schema", "extra"), REQUIRED, ids=[s.__name__ for s, _ in REQUIRED])
def test_a_reason_is_kept_stripped(schema: type[BaseModel], extra: dict[str, object]) -> None:
    assert schema(reason="  Checked the table  ", **extra).reason == "Checked the table"  # type: ignore[attr-defined]


def test_an_optional_reason_is_stripped_too() -> None:
    assert ConfirmIncidentIn(reason="  It is real ").reason == "It is real"
    assert ConfirmIncidentIn().reason is None
