"""Request and response models for work items."""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from aegis_sdlc.core.domain import StepKind, WorkItemStatus
from aegis_sdlc.core.json_types import JsonValue

_GITHUB_OWNER = re.compile(r"[A-Za-z0-9]+(-[A-Za-z0-9]+)*")

# ids Aegis assigns; the pattern keeps them safe to log, put in URLs and store as keys
Reference = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")]
Person = Annotated[str, Field(min_length=1, max_length=200)]


class RepositoryRef(BaseModel):
    """The repository to change and the code host it lives on (GitHub, GitLab, Bitbucket Cloud or Azure DevOps). `owner` is the GitHub account, the GitLab group (subgroups as `group/sub`), the Bitbucket workspace or the Azure DevOps `organization/project`; `name` is the repository. The host must be the one the operator registered the repository on (`aegis-sdlc repo add --provider`)."""

    model_config = ConfigDict(extra="forbid")

    host: Literal["github", "gitlab", "bitbucket", "azure"]
    # path segments of letters, digits, `.`, `_` and `-`, joined by `/`; each host narrows this (see the validator)
    owner: Annotated[
        str, Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
    ]
    name: Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")]

    @field_validator("name")
    @classmethod
    def _not_a_dot_path(cls, value: str) -> str:
        if value in (".", ".."):
            raise ValueError("is not a repository name")
        return value

    @model_validator(mode="after")
    def _owner_fits_the_host(self) -> RepositoryRef:
        segments = self.owner.split("/")
        if any(part in (".", "..") for part in segments):
            raise ValueError("owner is not a repository owner")
        if self.host == "github" and (len(self.owner) > 39 or not _GITHUB_OWNER.fullmatch(self.owner)):
            # GitHub accounts: letters, digits and single hyphens inside, at most 39 characters
            raise ValueError("owner is not a GitHub account name")
        if self.host == "bitbucket" and len(segments) != 1:
            raise ValueError("a Bitbucket owner is the workspace alone")
        if self.host == "azure" and len(segments) != 2:
            raise ValueError("an Azure DevOps owner is organization/project")
        return self


class WorkItemRequest(BaseModel):
    """A signed request from a client to turn one approved code fix into a pull request."""

    model_config = ConfigDict(extra="forbid")

    incident_id: Reference
    diagnosis_id: Reference
    plan_id: Reference
    approval_id: Reference
    approver: Person
    requester: Person
    repository: RepositoryRef
    base_branch: Annotated[str, Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9._/-]+$")]
    acceptance_check: Annotated[str, Field(min_length=1, max_length=4000)]
    # the environment of the repository whose app profile Pre QA, Post QA and the deployment check use (default profile when unset)
    environment: (
        Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")] | None
    ) = None

    @field_validator("base_branch")
    @classmethod
    def _valid_git_ref(cls, value: str) -> str:
        # the subset of git-check-ref-format that matters once the character set is limited;
        # a leading "-" would be read as an option by git
        if (
            ".." in value
            or "//" in value
            or value.startswith(("-", "/"))
            or value.endswith(("/", ".", ".lock"))
            or any(part.startswith(".") for part in value.split("/"))
        ):
            raise ValueError("is not a valid branch name")
        return value


class AnswerRequest(BaseModel):
    """The client's answer to the question a stage asked."""

    model_config = ConfigDict(extra="forbid")

    question_id: uuid.UUID
    answer: Annotated[str, Field(min_length=1, max_length=8000)]
    answered_by: Person


class CancelRequest(BaseModel):
    """Stop work on an item for good."""

    model_config = ConfigDict(extra="forbid")

    by: Person
    reason: Annotated[str, Field(min_length=1, max_length=2000)]


class EnvironmentResolvedRequest(BaseModel):
    """A person confirmed the environment problem is fixed, so the item is closed."""

    model_config = ConfigDict(extra="forbid")

    by: Person
    note: Annotated[str, Field(max_length=2000)] = ""


class RevertRequest(BaseModel):
    """A person wants the merged fix of an item reverted: a revert pull request is opened on the code host."""

    model_config = ConfigDict(extra="forbid")

    by: Person
    reason: Annotated[str, Field(min_length=1, max_length=2000)]


class ChangesRequestedRequest(BaseModel):
    """A reviewer wants changes to the pull request of a `DONE` item."""

    model_config = ConfigDict(extra="forbid")

    by: Person
    comments: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=4000)]], Field(min_length=1, max_length=20)
    ]


class OpenQuestionResponse(BaseModel):
    """The question an item in `NEEDS_INFO` is waiting on."""

    id: str
    question: str
    asked_at: datetime


class QuestionResponse(BaseModel):
    """A question and, once given, its answer."""

    id: str
    stage: str
    round: int
    question: str
    asked_at: datetime
    answered_at: datetime | None
    answer: str | None
    answered_by: str | None


class StepResponse(BaseModel):
    """One step-log entry of a work item."""

    id: int
    stage: str
    round: int
    kind: StepKind
    input: dict[str, JsonValue]
    rationale: str
    decision: str
    output: dict[str, JsonValue]
    at: datetime


class ScreenshotResponse(BaseModel):
    """One page the tester screenshotted from base or from the change; the PNG is fetched on its own."""

    id: uuid.UUID
    side: Literal["base", "work"]
    ordinal: int
    page_path: str
    page_status: int | None
    title: str | None
    error: str | None
    sha256: str | None
    has_image: bool
    created_at: datetime


class WorkItemResponse(BaseModel):
    """A work item as the client sees it."""

    id: str
    status: WorkItemStatus
    round: int
    incident_id: str
    approval_id: str
    repository: str
    base_branch: str
    reason: str | None
    reason_detail: str | None
    reproducible: bool | None
    pr_url: str | None
    pr_number: int | None
    branch_name: str | None
    # where the item will go next, once a work slot is free
    next_status: WorkItemStatus | None
    open_question: OpenQuestionResponse | None
    findings: list[JsonValue] | None
    summary: dict[str, JsonValue] | None
    created_at: datetime
    updated_at: datetime
