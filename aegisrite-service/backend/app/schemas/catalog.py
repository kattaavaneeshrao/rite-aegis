from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import Reason
from app.schemas.rule_detection import RuleDetection

BoxKind = Literal["frontend", "backend", "app", "database", "bus", "sftp", "saas"]


class RuleRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    component: str
    signature: str
    default_tier: str
    default_priority: str
    grouping_window_seconds: int
    action_code: str | None
    action_parameters: dict[str, Any] | None = None
    # The fault's ordered fix (story 19, G22): [{code, parameters}].
    action_plan: list[dict[str, Any]] | None = None
    enabled: bool
    # How the pre-filter recognises it in log lines (G5); none for the platform's U01 and U02.
    detection: dict[str, Any] | None = None
    pack_version: str


class ActionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    name: str
    description: str
    preview: str  # the call in words, with {param} placeholders (story 19)
    endpoint_path: str
    parameters_schema: dict[str, Any]
    precondition: str
    verification: str
    rollback: str
    affected_systems: list[str]
    # The kinds of box on the System Map it changes (story M-09).
    affects: list[str] = []
    enabled: bool
    pack_version: str


class PlanStep(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(pattern=r"^A[0-9]{2,3}$")
    # Strings that may use {entity}, {product}, {environment}, {rule} and the named groups of
    # the rule's message_regex.
    parameters: dict[str, str] = Field(default_factory=dict)


class RuleWrite(BaseModel):
    """A rule as an Admin writes it in the Catalog (story A-03)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    component: str = Field(min_length=1, max_length=64)
    signature: str = Field(min_length=1, max_length=4000)
    default_tier: Literal["auto", "approve", "human", "investigate"]
    default_priority: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]
    # Its fix, in order, under one approval; empty: no automatic fix.
    action_plan: list[PlanStep] = Field(default_factory=list, max_length=10)
    detection: RuleDetection
    reason: Reason


class ActionWrite(BaseModel):
    """An action as an Admin writes it in the Catalog (story A-03). Its endpoint path is the one
    the action-endpoint contract gives its code (contracts/action-endpoint.v1.yaml)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=128)
    description: str = Field(min_length=1, max_length=4000)
    preview: str = Field(min_length=1, max_length=500)
    endpoint_path: str = Field(min_length=1, max_length=255)
    parameters_schema: dict[str, Any]
    precondition: str = Field(min_length=1, max_length=4000)
    verification: str = Field(min_length=1, max_length=4000)
    rollback: str = Field(min_length=1, max_length=4000)
    affected_systems: list[str] = Field(default_factory=list, max_length=20)
    affects: list[BoxKind] = Field(min_length=1, max_length=7)
    enabled: bool
    reason: Reason


class PackImport(BaseModel):
    """A pack file to import (format aegis-pack/1), and why."""

    model_config = ConfigDict(extra="forbid")

    pack: dict[str, Any]
    reason: Reason
    # Only say what would change.
    dry_run: bool = False


class PackImported(BaseModel):
    # The application it went into, and the one the pack was written for (the same, or not).
    product: str
    written_for: str
    version: str
    changes: list[str]
    dry_run: bool
    # Whether its fault documents reached the knowledge base (story A-05); None on a dry run.
    knowledge: str | None = None


class RuleSaved(BaseModel):
    rule: RuleRead
    # Whether its fault document reached the knowledge base (story A-05).
    knowledge: str


class LogSettingRead(BaseModel):
    """An application's log mapping or freshness schedule, as last saved; `body` is None until
    one is set (story A-04)."""

    product: str
    body: dict[str, Any] | None
    revision: int | None = None
    updated_by: str | None = None
    updated_at: datetime | None = None


class LogSettingWrite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    body: dict[str, Any]
    reason: Reason


class LogMappingSuggestIn(BaseModel):
    """Suggest from Loki: which environment's saved Loki to read the sample from, and whether
    the model may be asked about what code can't find."""

    model_config = ConfigDict(extra="forbid")

    environment: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
    use_model: bool = True


class SuggestedField(BaseModel):
    field: str
    filled: float  # the share of the sample's lines the draft fills this field on
    sources: list[str]
    examples: list[str]
    note: str | None = None
    by_model: bool = False


class SuggestedAttribute(BaseModel):
    name: str
    source: str
    filled: float
    examples: list[str]


class SuggestedLine(BaseModel):
    text: str
    labels: dict[str, str]
    level: str | None
    component: str | None
    entity: str | None
    request_id: str | None
    attributes: dict[str, Any]


class LogMappingSuggestion(BaseModel):
    """A drafted log mapping, run over the sample it was drafted from. Not saved: `body` is what
    PUT log-mapping takes, once an Admin has checked it."""

    model_config = ConfigDict(from_attributes=True)

    body: dict[str, Any]
    lines: int
    formats: dict[str, int]
    fields: list[SuggestedField]
    attributes: list[SuggestedAttribute]
    unknown_levels: list[str]
    samples: list[SuggestedLine]
    # not_asked | used | no_change | no_model | model_down | invalid_answer | timeout | ...
    model: str
    notes: list[str]
