"""Request and response models shared by sandboxd's API and the worker's client."""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

WS_TOOLS: frozenset[str] = frozenset(
    {"ping", "version", "tree", "read", "grep", "stat", "diff", "write-set", "reset"}
)
"""Subcommands of `aegis-ws` that `exec` accepts (a test keeps them equal to `aegis_ws.COMMANDS`)."""

EXEC_STDOUT_CAP = 2 * 1024 * 1024
EXEC_STDERR_CAP = 64 * 1024
OUTPUT_TAIL_CAP = 64 * 1024
RESULT_FILES_MAX = 200
RESULT_BYTES_MAX = 5 * 1024 * 1024

_ENV_KEY = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
# substrings that mark a credential, a proxy setting or a cache location
_DENIED_ENV_PARTS = ("TOKEN", "SECRET", "PASSWORD", "KEY", "PROXY", "CACHE")
_DENIED_ENV_NAMES = frozenset({"HOME", "MAVEN_OPTS", "GRADLE_USER_HOME", "GOPATH"})
ENV_MAX_KEYS = 20
ENV_MAX_VALUE = 1024

_GITHUB_URL = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
# GitLab (gitlab.com or a self-managed host), Bitbucket (bitbucket.org: workspace/repo), Azure DevOps
# (dev.azure.com/org/project/_git/repo): each host named in SDLC_SANDBOX_GIT_HOSTS
_GITLAB_URL = re.compile(
    r"https://(?P<host>[A-Za-z0-9.-]+(?::[0-9]{1,5})?)/(?P<path>[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+)"
)
GIT_HOSTS_ENV = "SDLC_SANDBOX_GIT_HOSTS"
_GIT_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,199}")


def validate_caller_env(env: Mapping[str, str]) -> dict[str, str]:
    """Check the environment a caller wants for a run.

    Raises:
        ValueError: Too many keys, a malformed or denied key, or a value over 1 KB.
    """
    if len(env) > ENV_MAX_KEYS:
        raise ValueError(f"at most {ENV_MAX_KEYS} environment variables")
    for key, value in env.items():
        if not _ENV_KEY.fullmatch(key):
            raise ValueError(f"environment key {key!r} must match {_ENV_KEY.pattern}")
        if key in _DENIED_ENV_NAMES or any(part in key for part in _DENIED_ENV_PARTS):
            raise ValueError(f"environment key {key!r} is not allowed")
        if len(value.encode()) > ENV_MAX_VALUE or "\x00" in value:
            raise ValueError(f"the value of {key!r} is too long or has a NUL byte")
    return dict(env)


class CreateWorkspaceRequest(BaseModel):
    """`POST /v1/workspaces`."""

    workspace_id: uuid.UUID


class WorkspaceInfo(BaseModel):
    """One workspace as the Docker daemon reports it."""

    workspace_id: uuid.UUID
    created_at: datetime
    state: str


class ExecRequest(BaseModel):
    """`POST /v1/workspaces/{id}/exec`: run `aegis-ws <tool> <args...>` as argv, never a shell."""

    tool: str
    args: list[Annotated[str, Field(max_length=65536)]] = Field(default_factory=list, max_length=200)
    stdin: str | None = Field(default=None, max_length=EXEC_STDOUT_CAP)
    timeout_s: int = Field(default=60, ge=1, le=120)

    @field_validator("tool")
    @classmethod
    def _known_tool(cls, value: str) -> str:
        if value not in WS_TOOLS:
            raise ValueError(f"unknown tool {value!r}")
        return value

    @field_validator("args")
    @classmethod
    def _no_nul(cls, value: list[str]) -> list[str]:
        if any("\x00" in arg for arg in value):
            raise ValueError("arguments cannot contain NUL")
        return value


def allowed_git_hosts() -> frozenset[str]:
    """The non-GitHub hosts a clone or push may name: the comma-separated `SDLC_SANDBOX_GIT_HOSTS`, empty by default."""
    listed = (h.strip().lower() for h in os.environ.get(GIT_HOSTS_ENV, "").split(","))
    return frozenset(h for h in listed if h)


def check_git_url(value: str) -> str:
    """Accept `https://github.com/<owner>/<repo>[.git]` or a project URL on an allowed host (GitLab, Bitbucket, Azure).

    Raises:
        ValueError: The URL is not one of those (credentials, a query, `..`, an unlisted host and so on).
    """
    bare = value.removesuffix(".git")
    if ".." in value:
        raise ValueError("url must be https://github.com/<owner>/<repo>[.git]")
    if _GITHUB_URL.fullmatch(bare):
        return value
    found = _GITLAB_URL.fullmatch(bare)
    if found is None or found.group("host").lower() not in allowed_git_hosts():
        raise ValueError(
            "url must be https://github.com/<owner>/<repo>[.git] or a project URL on a host listed in "
            f"{GIT_HOSTS_ENV}"
        )
    return value


def git_username(url: str) -> str | None:
    """The username git sends with the token for this URL; None for GitHub (the askpass script's default).

    Bitbucket Cloud takes `x-token-auth` (access tokens), Azure DevOps (`.../_git/...`) any name with the PAT as the
    password (`pat`), GitLab `oauth2`.
    """
    parts = urlsplit(url)
    if url.startswith("https://github.com/"):
        return None
    if (parts.hostname or "").lower() == "bitbucket.org":
        return "x-token-auth"
    if "/_git/" in parts.path:
        return "pat"
    return "oauth2"


class ExecResult(BaseModel):
    """What the tool printed; stdout is cut at 2 MB and stderr at 64 KB."""

    exit_code: int
    stdout: str
    stderr: str


class GitSource(BaseModel):
    """Clone a GitHub repository. The token reaches git only through `GIT_ASKPASS` on that one exec."""

    kind: Literal["git"] = "git"
    url: str
    ref: str
    token: str | None = Field(default=None, repr=False)

    @field_validator("url")
    @classmethod
    def _github_https(cls, value: str) -> str:
        return check_git_url(value)

    @field_validator("ref")
    @classmethod
    def _plain_ref(cls, value: str) -> str:
        # no leading dash (option injection), no `..` or trailing slash (not a ref git would accept anyway)
        if not _GIT_REF.fullmatch(value) or ".." in value or value.endswith("/"):
            raise ValueError("ref must be a branch, tag or commit name")
        return value


class FixtureSource(BaseModel):
    """Unpack a tarball shipped in the workspace image; tests only."""

    kind: Literal["fixture"] = "fixture"
    name: str = Field(pattern=r"^[a-z0-9-]+$", max_length=64)


class FetchRequest(BaseModel):
    """`POST /v1/workspaces/{id}/fetch`."""

    source: Annotated[GitSource | FixtureSource, Field(discriminator="kind")]


class FetchResult(BaseModel):
    """The commit `base/` is at."""

    base_commit: str


_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_PUSH_BRANCH = re.compile(r"aegis/[A-Za-z0-9][A-Za-z0-9._/-]{0,180}")
_IDENT = re.compile(r"[^<>\x00-\x1f]{1,100}")
PUSH_PATHS_MAX = 200


class PushRequest(BaseModel):
    """`POST /v1/workspaces/{id}/push`: commit the listed files of `work/` on top of `base_commit` and push a branch.

    The branch is always a new ref under `aegis/` and is never forced, so a protected or base branch cannot be hit.
    The token reaches git only through `GIT_ASKPASS` on the one exec that talks to GitHub.
    """

    url: str
    branch: str
    base_commit: str
    # the branch tip the caller expects on the remote (the last publish), or None when the branch must not exist yet
    expected_remote_head: str | None = None
    # exactly the changed files to commit; every other difference in the tree is left out
    paths: list[Annotated[str, Field(min_length=1, max_length=400)]] = Field(
        min_length=1, max_length=PUSH_PATHS_MAX
    )
    message: str = Field(min_length=1, max_length=20_000)
    author_name: str
    author_email: str
    token: str = Field(min_length=1, repr=False)

    @field_validator("url")
    @classmethod
    def _github_https(cls, value: str) -> str:
        return check_git_url(value)

    @field_validator("branch")
    @classmethod
    def _aegis_branch(cls, value: str) -> str:
        if (
            not _PUSH_BRANCH.fullmatch(value)
            or ".." in value
            or value.endswith(("/", ".lock", "."))
            or "//" in value
        ):
            raise ValueError("branch must be a new branch under aegis/")
        return value

    @field_validator("base_commit", "expected_remote_head")
    @classmethod
    def _sha(cls, value: str | None) -> str | None:
        if value is not None and not _SHA.fullmatch(value):
            raise ValueError("must be a full commit hash")
        return value

    @field_validator("paths")
    @classmethod
    def _plain_paths(cls, value: list[str]) -> list[str]:
        for path in value:
            parts = path.split("/")
            if (
                path.startswith(("/", "-"))
                or "\x00" in path
                or "\\" in path
                or any(part in ("", ".", "..") or part.lower() == ".git" for part in parts)
            ):
                raise ValueError(f"path {path!r} is not a plain relative path")
        return value

    @field_validator("author_name", "author_email")
    @classmethod
    def _identity(cls, value: str) -> str:
        if not _IDENT.fullmatch(value) or "\n" in value:
            raise ValueError("not a valid commit identity")
        return value

    @field_validator("message")
    @classmethod
    def _no_nul_message(cls, value: str) -> str:
        if "\x00" in value:
            raise ValueError("the message cannot contain NUL")
        return value


class PushResult(BaseModel):
    """The branch tip after a push. `changed` is False when the branch already held exactly this tree."""

    head_sha: str
    changed: bool


class RunRequest(BaseModel):
    """`POST /v1/workspaces/{id}/runs`: build and test one side of the workspace on a snapshot."""

    side: Literal["base", "work"]
    image: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,63}$")
    install: str | None = Field(default=None, max_length=10_000)
    test: str = Field(min_length=1, max_length=10_000)
    env: dict[str, str] = Field(default_factory=dict)
    timeout_s: int = Field(ge=10)
    result_globs: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=list, max_length=10
    )

    @field_validator("env")
    @classmethod
    def _allowed_env(cls, value: dict[str, str]) -> dict[str, str]:
        return validate_caller_env(value)

    @field_validator("install", "test")
    @classmethod
    def _no_nul_command(cls, value: str | None) -> str | None:
        if value is not None and "\x00" in value:
            raise ValueError("commands cannot contain NUL")
        return value

    @field_validator("result_globs")
    @classmethod
    def _relative_globs(cls, value: list[str]) -> list[str]:
        for pattern in value:
            if pattern.startswith("/") or ".." in pattern.split("/") or "\x00" in pattern:
                raise ValueError("result globs must be relative paths under /src without `..`")
        return value


class RunStarted(BaseModel):
    """`202` answer to starting a run."""

    run_id: str


class ResultFile(BaseModel):
    """A file collected from the snapshot after the run. A `.png` (a screenshot) comes base64-encoded."""

    path: str
    content: str
    encoding: Literal["utf-8", "base64"] = "utf-8"


type RunPhase = Literal["snapshot", "install", "test", "collect", "done"]


class RunStatus(BaseModel):
    """`GET /v1/runs/{id}`. `phase` is the step a running run is in, or where a finished one stopped."""

    model_config = ConfigDict(frozen=True)

    status: Literal["running", "finished"]
    phase: RunPhase
    install_exit_code: int | None = None
    exit_code: int | None = None
    timed_out: bool = False
    output_tail: str = ""
    result_files: list[ResultFile] = Field(default_factory=list)
    # set when the run could not be carried out (image unavailable, workspace deleted), not when tests fail
    error: str | None = None
