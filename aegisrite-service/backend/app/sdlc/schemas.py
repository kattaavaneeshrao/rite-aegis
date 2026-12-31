"""The shapes of the SDLC endpoints (contracts/sdlc-service.v1.yaml, components.schemas), the
code-fix hand-off included.

`tests/test_sdlc_contract.py` checks that each one here is the schema the contract carries.
"""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from typing_extensions import TypeAliasType

from app.schemas.common import Reason

LlmAgent = Literal["sdlc_pre_qa", "sdlc_planner", "sdlc_coder", "sdlc_reviewer", "sdlc_post_qa"]
# The agents of the service that call a model, in the order the service runs them.
LLM_AGENTS: tuple[LlmAgent, ...] = (
    "sdlc_pre_qa",
    "sdlc_planner",
    "sdlc_coder",
    "sdlc_reviewer",
    "sdlc_post_qa",
)

JsonValue = TypeAliasType(
    "JsonValue", "str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]"
)


class LlmPart(BaseModel):
    """One part of the prompt. With a `label` it is data (quoted, screened, never an
    instruction); without one, an instruction."""

    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user"]
    content: Annotated[str, StringConstraints(min_length=1, max_length=200_000)]
    label: Annotated[str, StringConstraints(min_length=1, max_length=60)] | None = Field(
        default=None,
        description='Names the data ("file src/app.py", "test output"). Only on a `user` part.',
    )

    @model_validator(mode="after")
    def _data_is_user_text(self) -> Self:
        if self.label is not None and self.role != "user":
            raise ValueError("a labelled (data) part must have the role user")
        return self


class LlmCompleteRequest(BaseModel):
    """One model call for one of the service's agents."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    messages: Annotated[list[LlmPart], Field(min_length=1, max_length=64)]
    json_schema: dict[str, Any] | None = Field(
        default=None,
        alias="schema",
        description=(
            "JSON Schema (draft 2020-12, at most 32 KB) the answer must match. "
            "Without it the answer is text."
        ),
    )
    max_tokens: int = Field(
        default=4096, ge=1, le=16_384, description="The most tokens the model may write."
    )
    timeout_seconds: float = Field(
        ge=1,
        le=300,
        description="The whole call, repair included; the model's own timeout also applies.",
    )
    incident_id: (
        Annotated[
            str, StringConstraints(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")
        ]
        | None
    ) = Field(
        default=None,
        description=(
            "The incident the call is for (its key or UUID), so the run is linked to it and a "
            "pause in its product or environment applies."
        ),
    )


class LlmUsage(BaseModel):
    """What the call cost."""

    input_tokens: int | None
    output_tokens: int | None
    attempts: int = Field(description="2 when the first answer was repaired.")


class LlmCompleteData(BaseModel):
    """The model's answer. Exactly one of `content` and `structured` is set."""

    content: str | None
    structured: JsonValue
    model_alias: str = Field(description="The model's name in the Aegis console.")
    latency_ms: int
    usage: LlmUsage
    flagged_lines: int = Field(
        description=(
            "Lines of the data parts that read like instructions to a model. They were quoted as "
            "data and not obeyed."
        )
    )
    run_id: str = Field(description="The agent run Aegis recorded for this call.")


class WorkContextIncident(BaseModel):
    """The incident, as the planner needs it."""

    id: str
    key: str
    title: str
    summary: str
    product: str
    environment: str
    entity: str
    rule_id: str
    priority: str
    status: str
    first_seen_at: datetime
    last_seen_at: datetime


class WorkContextDiagnosis(BaseModel):
    """The diagnosis Aegis accepted (the latest draft that was not rejected)."""

    id: str
    version: int
    cause: str
    steps: list[str]
    risks: list[str]
    confidence: float | None


class WorkContextPlan(BaseModel):
    """Planning's answer for this incident, a code change needed."""

    id: str
    round: int
    plan_kind: Literal["code_change_needed"]
    code_change: str = Field(
        description="What has to change in the code, as Planning described it."
    )
    decided_at: datetime


class WorkContextApproval(BaseModel):
    """The approval of the code fix, when there is one."""

    id: str
    state: str
    decided_by: str | None
    requested_by: str


class WorkContext(BaseModel):
    """What the SDLC service reads about an incident before planning. Evidence lines are
    redacted."""

    incident: WorkContextIncident
    evidence: list[str]
    evidence_truncated: bool = Field(
        description="True when older lines were left out (only the latest 100 are sent)."
    )
    diagnosis: WorkContextDiagnosis | None
    plan: WorkContextPlan | None
    approval: WorkContextApproval | None


EventType = Literal[
    "accepted",
    "rejected",
    "needs_info",
    "not_reproducible",
    "environment_issue",
    "pr_opened",
    "done",
    "rework",
    "merged",
    "deployed",
    "post_qa_failed",
    "resolved",
    "closed",
    "failed",
    "revert_opened",
    "step",
]
ULID_PATTERN = r"^[0-9A-HJKMNP-TV-Z]{26}$"


# --- the service calls Aegis ---


class ClientReference(BaseModel):
    """The client's own ids, so the event is matched without a lookup."""

    model_config = ConfigDict(extra="ignore")

    incident_id: str = Field(min_length=1, max_length=64)
    approval_id: str = Field(min_length=1, max_length=64)


class SdlcEventIn(BaseModel):
    """One event, delivered by the service (EventEnvelope). `data` depends on `type`; each
    reader takes only the fields it knows."""

    model_config = ConfigDict(extra="ignore")

    event_id: str = Field(pattern=ULID_PATTERN)
    type: EventType
    work_item_id: str = Field(min_length=1, max_length=64)
    client_reference: ClientReference
    occurred_at: datetime
    round: int = Field(ge=0, le=100)
    data: dict[str, Any] = Field(default_factory=dict)


class ApprovalRepository(BaseModel):
    """The repository the approved change was sent for."""

    host: str
    owner: str
    name: str


class ApprovalConfirmation(BaseModel):
    """The `data` of the approval answer (AegisApprovalData).

    Besides who approved, it says what was approved: the repository, base branch, plan,
    diagnosis, environment and the SHA-256 of the acceptance check (the text that becomes the
    Coder's instructions), all from the exact request stored when the person approved. A caller
    must refuse a work item that differs in any of them."""

    approval_id: str
    incident_id: str
    approver: str
    requester: str
    recorded_in_ledger: bool
    repository: ApprovalRepository
    base_branch: str
    plan_id: str
    diagnosis_id: str
    environment: str
    acceptance_check_sha256: str


# --- people approve, reject, answer ---


class CodeFixApproveIn(BaseModel):
    """Approving the code change needs a reason (BRD 6.5)."""

    model_config = ConfigDict(extra="forbid")

    reason: Reason


class CodeFixAsked(BaseModel):
    incident_id: uuid.UUID
    status: str


class CodeFixRequestIn(BaseModel):
    """Asking for a code fix on an incident that was logged only needs a reason."""

    model_config = ConfigDict(extra="forbid")

    reason: Reason


class CodeFixRejectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason


class CodeFixAnswerIn(BaseModel):
    """The approver's answer to the question the coding agent asked."""

    model_config = ConfigDict(extra="forbid")

    question_id: uuid.UUID
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=8000)]


class CodeFixCancelIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Reason


class EnvironmentResolvedIn(BaseModel):
    """An operator confirms the environment problem Pre QA found is fixed."""

    model_config = ConfigDict(extra="forbid")

    note: Annotated[str, StringConstraints(max_length=2000)] = ""


class CodeFixRevertIn(BaseModel):
    """Why the merged fix is reverted (Post QA failed, or the fix misbehaves)."""

    model_config = ConfigDict(extra="forbid")

    reason: Reason


class CodeFixChangesIn(BaseModel):
    """What the reviewer wants changed in the pull request."""

    model_config = ConfigDict(extra="forbid")

    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=4000)]


# --- the console reads ---


class CodeFixRejected(BaseModel):
    """A person turned the code change down; the incident stays open for people."""

    incident_id: uuid.UUID
    status: Literal["rejected"] = "rejected"


class CodeFixApprovalRead(BaseModel):
    """The approval behind the work item."""

    approval_id: uuid.UUID
    approver: str
    requester: str
    reason: str
    approved_at: datetime


class OpenQuestionRead(BaseModel):
    id: str
    question: str
    stage: str | None = None
    asked_at: datetime | None = None
    reminder: bool = False


class WatchRead(BaseModel):
    """Oversight's watch of a resolved fix (SDLC v5): the incident stays open until it ends."""

    # `watching`, `closed` (no recurrence: the incident was closed), `reopened` (the error came
    # back; a person approves a new fix) or `flagged` (it came back again: a person must look).
    status: Literal["watching", "closed", "reopened", "flagged"]
    started_at: datetime
    watching_until: datetime
    check_every_seconds: int
    checks_done: int
    last_check_at: datetime | None
    # What the last check found: `recurred` and a sentence (with the evidence when it recurred).
    last_check: dict[str, Any] | None
    ended_at: datetime | None
    error_signature: str | None
    merge_sha: str | None
    pr_url: str | None
    # Earlier watches of this incident that ended reopened or flagged.
    earlier_reopens: int
    # The closing steps: the knowledge entry and the SDLC ledger's closure call.
    knowledge_written: bool
    ledger_notified: bool
    last_error: str | None


class CodeFixSummary(BaseModel):
    """The Code tab's summary of an incident's latest code fix (`GET /incidents/{id}/code`)."""

    incident_id: uuid.UUID
    # The SDLC Service's id; null until it answered (the first send can be retrying).
    work_item_id: str | None
    # SUBMITTING, SUBMIT_FAILED, RECEIVED, ACCEPTED, REJECTED, PRE_QA, ENVIRONMENT_ISSUE,
    # NOT_REPRODUCIBLE, NEEDS_INFO, CODING, PR_OPEN, DONE, MERGED, DEPLOYING, POST_QA, RESOLVED,
    # CLOSED, FAILED or CANCELLED.
    status: str
    round: int
    max_rounds: int
    not_reproduced: bool
    not_reproduced_reason: str | None
    mr_url: str | None
    # The same link under the contract's name, and the number in it, for "View on GitHub": the
    # merge is decided in GitHub's review, not in Aegis.
    pr_url: str | None = None
    pr_number: int | None = None
    approval: CodeFixApprovalRead
    repository: str
    base_branch: str
    open_question: OpenQuestionRead | None
    # How it ended, from the service (`rejected` or `failed`'s reason and detail).
    end_reason: str | None
    end_detail: str | None
    # The change summary of `done` and `merged`: plan, test files, change summary, files.
    summary: dict[str, Any] | None
    # Sending to the service: tries so far, why the last one failed, when the next one is due.
    attempts: int
    last_error: str | None
    next_attempt_at: datetime | None
    # Code fixes tried on this incident, this one included (a closed or failed one can be followed
    # by another after Planning plans again).
    work_item_count: int
    created_at: datetime
    updated_at: datetime
    # Oversight's watch after the service reported the fix resolved; null before that.
    watch: WatchRead | None = None
    # The pull request that reverts the merged fix, once a person asked for it; null before.
    revert_pr_url: str | None = None
    revert_pr_number: int | None = None
