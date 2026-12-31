"""The decision gate's input and output (TRD 6.4, decisions D3 and D10).

These models are the contract between Aegis and `aegis.execution.decide`. Running
`python -m app.schemas.gate` from backend/ writes them as JSON Schema to
contracts/decision-gate/,
and a test fails if the committed files drift from the models.
"""

import json
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    model_validator,
)

Tier = Literal["auto", "approve", "human", "investigate"]
EnvMode = Literal["shadow", "supervised", "autonomous"]
Outcome = Literal["HOLD", "SHADOW", "NEEDS_APPROVAL", "NO_ACTION", "RUN"]

SCHEMA_DIR = Path(__file__).resolve().parents[3] / "contracts" / "decision-gate"
CLOCK_PATTERN = r"^([01][0-9]|2[0-3]):[0-5][0-9]$"

NonEmpty = Annotated[str, Field(min_length=1)]
WeekDay = Annotated[StrictInt, Field(ge=1, le=7)]


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class GateAction(_Contract):
    id: NonEmpty
    enabled: StrictBool
    entity_count: StrictInt = Field(ge=1)


class GateApproval(_Contract):
    """A person's approval, which releases checks 6, 7 and 8 (decision E2)."""

    present: StrictBool
    # The approval's id, recorded with the decision; the gate itself doesn't read it.
    id: NonEmpty | None = None


class GateKillswitch(_Contract):
    on: StrictBool
    # True when the kill switch could not be read; `on` is then true as well (TRD 18.4).
    unreadable: StrictBool


class ScopeEntry(_Contract):
    """A pause or forced-shadow entry. A missing product or environment means all of them."""

    agent: NonEmpty
    product: str | None = None
    environment: str | None = None


class HoldEntry(_Contract):
    entity: NonEmpty


class TimeWindow(_Contract):
    """An allowed time window in UTC: ISO weekdays (1 = Monday), start inclusive, end exclusive."""

    days: list[WeekDay] = Field(min_length=1)
    start: str = Field(pattern=CLOCK_PATTERN)
    end: str = Field(pattern=CLOCK_PATTERN)

    @model_validator(mode="after")
    def _starts_before_it_ends(self) -> Self:
        if self.start >= self.end:
            raise ValueError("window start must be before its end")
        return self


class Freeze(_Contract):
    start: AwareDatetime
    end: AwareDatetime


class GateLimits(_Contract):
    per_hour: StrictInt | None = Field(default=None, ge=0)
    per_action_entities: StrictInt | None = Field(default=None, ge=1)
    windows: list[TimeWindow] = Field(default_factory=list)
    freezes: list[Freeze] = Field(default_factory=list)


class GateCounters(_Contract):
    actions_last_hour: StrictInt = Field(ge=0)


class DecisionInput(_Contract):
    """Everything the gate needs, read from the database at decision time."""

    schema_version: Literal[1] = 1
    now: AwareDatetime
    product: NonEmpty
    environment: NonEmpty
    entity: NonEmpty
    rule: NonEmpty
    agent: NonEmpty
    tier: Tier
    env_mode: EnvMode
    action: GateAction
    approval: GateApproval
    killswitch: GateKillswitch
    agent_pauses: list[ScopeEntry]
    holds: list[HoldEntry]
    forced_shadow: list[ScopeEntry]
    allow_list: list[str]
    limits: GateLimits
    counters: GateCounters


class GateResult(_Contract):
    outcome: Outcome
    check: StrictInt = Field(ge=0, le=10)
    reason: NonEmpty


class Decision(GateResult):
    """The gate's answer. In Shadow, `would_be` says what checks 5-10 would have decided."""

    policy_version: str = "unknown"
    would_be: GateResult | None = None

    @model_validator(mode="after")
    def _would_be_only_in_shadow(self) -> Self:
        if (self.outcome == "SHADOW") != (self.would_be is not None):
            raise ValueError("would_be is present exactly when the outcome is SHADOW")
        return self


def json_schemas() -> dict[str, dict[str, object]]:
    """The contract as JSON Schema, keyed by file name."""
    return {
        "decide-input.v1.json": DecisionInput.model_json_schema(),
        "decide-output.v1.json": Decision.model_json_schema(),
    }


def write_json_schemas() -> None:
    SCHEMA_DIR.mkdir(parents=True, exist_ok=True)
    for name, schema in json_schemas().items():
        (SCHEMA_DIR / name).write_text(
            json.dumps(schema, indent=2) + "\n", encoding="utf-8", newline="\n"
        )


if __name__ == "__main__":
    write_json_schemas()
