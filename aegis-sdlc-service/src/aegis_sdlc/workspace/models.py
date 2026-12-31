"""Values the workspace tools take and return."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


class _Model(BaseModel):
    model_config = ConfigDict(frozen=True)


class ReplaceEdit(_Model):
    """Replace `old` (which must appear exactly once) with `new`."""

    action: Literal["replace"] = "replace"
    path: str
    old: str
    new: str


class CreateEdit(_Model):
    """Create a file that does not exist yet."""

    action: Literal["create"] = "create"
    path: str
    content: str


class DeleteEdit(_Model):
    """Delete a file that exists."""

    action: Literal["delete"] = "delete"
    path: str


Edit = Annotated[ReplaceEdit | CreateEdit | DeleteEdit, Field(discriminator="action")]

type Level = Literal["block", "warn"]
type EditScope = Literal["coder", "qa"]
"""Who proposes: the Coder may not touch tests or test infrastructure; QA may only add new test files."""


class PolicyFinding(_Model):
    """One thing the policy found. A `block` refuses the proposal; a `warn` goes to the Reviewer."""

    level: Level
    code: str
    message: str
    path: str = ""


class FileChange(_Model):
    """One file a proposal touches, with the lines it adds and removes."""

    path: str
    action: Literal["create", "modify", "delete"]
    added: int
    removed: int


class ProposalResult(_Model):
    """The outcome of `propose`. A refusal is a normal result: the agent reads the findings and tries again."""

    ok: bool
    findings: list[PolicyFinding] = Field(default_factory=list)
    files: list[FileChange] = Field(default_factory=list)
    diff: str = ""
    revision: int | None = None


class RepoPolicy(_Model):
    """Per-repository limits. `protected_paths` extends the built-in floor and can never shrink it."""

    protected_paths: tuple[str, ...] = ()
    max_files_changed: int = Field(default=8, ge=1)
    max_lines_changed: int = Field(default=400, ge=1)


class TreeEntry(_Model):
    """A file or directory in a listing."""

    path: str
    type: Literal["file", "dir"]
    size: int


class ReadResult(_Model):
    """A slice of one file, redacted. Lines are 1-based and inclusive."""

    path: str
    start: int
    end: int
    total_lines: int
    content: str
    truncated: bool


class GrepHit(_Model):
    """One matching line, redacted."""

    path: str
    line: int
    text: str


class RevisionRecord(_Model):
    """A stored revision: one accepted proposal."""

    number: int
    round: int
    summary: str
    files: list[FileChange]
    findings: list[PolicyFinding]
    accepted: bool
    diff: str
    created_at: datetime
