"""Request and response models for registering repositories over the API."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from aegis_sdlc.schemas.work_items import RepositoryRef

# an environment of an app: `production`, `staging`, `dev-2` ...
EnvironmentName = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]
HostName = Literal["github", "gitlab", "bitbucket", "azure"]
BaseBranch = Annotated[str, Field(min_length=1, max_length=255, pattern=r"^[A-Za-z0-9._/-]+$")]


class _RepositoryBody(BaseModel):
    """The fields every repository call carries. The owner and name rules are those of a work item's repository."""

    model_config = ConfigDict(extra="forbid")

    host: HostName
    owner: Annotated[
        str, Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
    ]
    name: Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._-]+$")]

    @model_validator(mode="after")
    def _as_a_work_item_repository(self) -> _RepositoryBody:
        RepositoryRef(host=self.host, owner=self.owner, name=self.name)
        return self


def _valid_branch(value: str) -> str:
    # the same rule as a work item's base branch
    if (
        ".." in value
        or "//" in value
        or value.startswith(("-", "/"))
        or value.endswith(("/", ".", ".lock"))
        or any(part.startswith(".") for part in value.split("/"))
    ):
        raise ValueError("is not a valid branch name")
    return value


class AppProfileRequest(BaseModel):
    """The deployed app of one environment, as Pre QA, Post QA and the deployment check reach it."""

    model_config = ConfigDict(extra="forbid")

    url: str | None = None
    version_url: str | None = None
    allow_writes: bool = False


class RegisterRepositoryRequest(_RepositoryBody):
    """Register a repository for the calling client, and the app profile of one environment of it."""

    host_url: str | None = None
    base_branch: BaseBranch
    environment: EnvironmentName
    app: AppProfileRequest = Field(default_factory=AppProfileRequest)

    _branch = field_validator("base_branch")(_valid_branch)


class CheckRepositoryRequest(_RepositoryBody):
    """Check that the service can work on a repository."""

    host_url: str | None = None
    base_branch: BaseBranch

    _branch = field_validator("base_branch")(_valid_branch)


class RemoveRepositoryRequest(_RepositoryBody):
    """Drop one environment's app profile, or (no environment) stop allowing the repository."""

    environment: EnvironmentName | None = None


class RepositoryCheckResult(BaseModel):
    """One thing that was checked, in plain words."""

    name: str
    ok: bool
    detail: str


class CheckOutcome(BaseModel):
    """What one named check found."""

    ok: bool
    detail: str


class CheckRepositoryResponse(BaseModel):
    """The checks of a repository; `ok` when every one passed."""

    ok: bool
    checks: list[RepositoryCheckResult]


class RegisterRepositoryResponse(BaseModel):
    """The repository is registered; `checks` is what the code host said, by check name (it never blocks registering)."""

    registered: Literal[True] = True
    repository_id: str
    checks: dict[str, CheckOutcome]


class RemoveRepositoryResponse(BaseModel):
    """What was removed: an environment's app profile (`removed` is False when it had none) or the repository."""

    removed: bool
    scope: Literal["environment", "repository"]
