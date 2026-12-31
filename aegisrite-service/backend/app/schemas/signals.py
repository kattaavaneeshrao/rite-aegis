"""What flows through Kafka between the signal stages (detection plan sections 5 and 6.3).

These pydantic models are the source of truth for the contracts. `python -m app.schemas.signals`
writes them as JSON Schema to schemas/signals/, and a test fails if the committed files drift.

- signal-envelope.v1.json: a signal, on signals.raw.<product> and signals.norm.<product>. It is
  the connector SDK's `SignalEvent` (TRD 8.1), so connectors and ingest share one model.
- candidate.v1.json: something worth deciding on, on candidates.<product>. Raised by the
  pre-filter, a rule-free check or a failing probe, never by AI.
- dlq-record.v1.json: a signal ingest refused, with the reason, on signals.dlq.<product>.
"""

import json
from datetime import datetime
from pathlib import Path
from typing import Literal, Self

from aegis_connector.events import SignalEvent
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.schemas.incident import ENTITY_PATTERN

SCHEMA_DIR = Path(__file__).resolve().parents[3] / "schemas" / "signals"
SCHEMA_VERSION: Literal["1"] = "1"
ULID_PATTERN = r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$"
KEY_PATTERN = r"^[A-Z][A-Z0-9_]{0,31}$"
# Pack rules are F<nn>; U01 and U02 are the platform's unclassified-anomaly rules (G9).
RULE_PATTERN = r"^[FU][0-9]{2,3}$"
MAX_EVIDENCE_LINES = 20
MAX_LINE_CHARS = 4000

# unreachable: a component on the System Map stopped answering its probe (story M-07).
# db_slow, db_pool: a database box answers several times slower than usual, or its connections
# are nearly all in use (database monitoring).
CandidateKind = Literal[
    "rule_match",
    "new_error_type",
    "rate_spike",
    "freshness_breach",
    "silence",
    "unreachable",
    "db_slow",
    "db_pool",
]
RULE_FREE_KINDS: tuple[CandidateKind, ...] = (
    "new_error_type",
    "rate_spike",
    "freshness_breach",
    "silence",
    "unreachable",
    "db_slow",
    "db_pool",
)


class EvidenceLine(BaseModel):
    """One redacted log line behind a candidate, with what identifies it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    signal_id: str = Field(pattern=ULID_PATTERN)
    time: AwareDatetime
    level: str | None = None
    component: str | None = None
    request_id: str | None = None
    line: str = Field(max_length=MAX_LINE_CHARS)


class Candidate(BaseModel):
    """Something the Detection workflow must decide on: an incident, Suspected, or dismissed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1"] = SCHEMA_VERSION
    id: str = Field(pattern=ULID_PATTERN, description="ULID; the dedupe key")
    product: str = Field(pattern=KEY_PATTERN)
    environment: str = Field(pattern=KEY_PATTERN)
    kind: CandidateKind
    # Set exactly when kind is rule_match.
    rule_code: str | None = Field(default=None, pattern=RULE_PATTERN)
    match: Literal["full", "partial"] | None = None
    component: str | None = Field(default=None, max_length=128)
    entity: str | None = Field(default=None, pattern=ENTITY_PATTERN)
    # Candidates with the same key are decided together (detection plan 7.1).
    group_key: str = Field(min_length=1, max_length=255)
    first_seen: AwareDatetime
    last_seen: AwareDatetime
    count: int = Field(ge=1)
    # How long a rule-free condition has held; the fallback opens U01 at 10 minutes.
    persisted_minutes: int = Field(default=0, ge=0)
    # What the check measured, e.g. {"rate": 42, "baseline": 9} or {"template": "..."}.
    details: dict[str, JsonValue] = Field(default_factory=dict)
    evidence: list[EvidenceLine] = Field(min_length=1, max_length=MAX_EVIDENCE_LINES)
    raised_at: AwareDatetime

    @model_validator(mode="after")
    def _rule_fields_match_kind(self) -> Self:
        if self.kind == "rule_match":
            if self.rule_code is None or self.match is None:
                raise ValueError("a rule_match candidate needs rule_code and match")
            if self.entity is None:
                raise ValueError("a rule_match candidate needs the entity it fired on")
        elif self.rule_code is not None or self.match is not None:
            raise ValueError(f"a {self.kind} candidate has no rule_code or match")
        if self.last_seen < self.first_seen:
            raise ValueError("last_seen is before first_seen")
        return self


class DeadLetter(BaseModel):
    """A signal ingest refused. The stream carries on; this says what and why."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["1"] = SCHEMA_VERSION
    stage: Literal["ingest"]
    reason: str = Field(min_length=1, max_length=500)
    source_topic: str = Field(min_length=1)
    partition: int = Field(ge=0)
    offset: int = Field(ge=0)
    # The message as received; may not parse as a signal, which is often why it is here.
    event: JsonValue
    at: AwareDatetime


def topic(prefix: str, product: str) -> str:
    """`<prefix>.<product in lower case>`, as kafka-init creates them."""
    return f"{prefix}.{product.lower()}"


def rule_group_key(rule_code: str, entity: str) -> str:
    """Rule matches on the same rule and entity are decided together, like incidents group."""
    return f"{rule_code}:{entity}"


def anomaly_group_key(component: str, at: datetime, window_minutes: int) -> str:
    """Rule-free candidates group per component per window (detection plan 7.1, P2-04)."""
    bucket = int(at.timestamp()) // (window_minutes * 60)
    return f"anomaly:{component}:{bucket}"


def json_schemas() -> dict[str, dict[str, object]]:
    return {
        "signal-envelope.v1.json": SignalEvent.model_json_schema(),
        "candidate.v1.json": Candidate.model_json_schema(),
        "dlq-record.v1.json": DeadLetter.model_json_schema(),
    }


def write_json_schemas() -> None:
    SCHEMA_DIR.mkdir(parents=True, exist_ok=True)
    for name, schema in json_schemas().items():
        (SCHEMA_DIR / name).write_text(
            json.dumps(schema, indent=2) + "\n", encoding="utf-8", newline="\n"
        )


if __name__ == "__main__":
    write_json_schemas()
