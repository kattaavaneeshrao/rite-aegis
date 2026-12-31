"""App-down mode of Pre QA: the deployed app does not answer at all, so the problem is diagnosed from the same commit.

A completely crashed app has nothing to reproduce on, and "I could not reproduce it" would be a wrong answer: the
app is plainly broken. Pre QA first probes the app (`probe_app`). When every probed path is unreachable or answers
5xx, it finds the deployed commit, starts that exact commit in the sandbox with the repository's preview profile
(`workspace/preview.py`, `repo set-preview`) and compares what happens with what Aegis saw (`diagnose`):

* it crashes the same way: a code issue (the reproduction is the startup failure);
* it starts fine: an environment issue (something the deployed app has and the sandbox does not);
* it cannot be run, or fails in another way: the code-level path, where the model maps the evidence onto the code
  and a person is asked when that cannot be done.

Nothing here writes to the work tree; the one change to the workspace (fetching the deployed commit) is undone.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal, Protocol

import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.domain import Stage, StageRunStatus
from aegis_sdlc.integrations.app_probe import Probe, commit_from_version
from aegis_sdlc.models.tables import Repository, StageRun, WorkItem
from aegis_sdlc.repositories import screenshots as screenshots_repo
from aegis_sdlc.repositories import workspaces as workspaces_repo
from aegis_sdlc.sandbox.client import SandboxClient, SandboxError, SandboxUnavailable
from aegis_sdlc.sandbox.models import FixtureSource, GitSource, RunRequest, RunStatus
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.detect import RESULTS_DIR
from aegis_sdlc.workspace.lifecycle import WorkspaceError, source_for
from aegis_sdlc.workspace.preview import PreviewProfile

WAIT_FOR_APP_SECONDS = 45
LOG_CHARS = 6000
_RESULT_REL = RESULTS_DIR.removeprefix("/src/") + "/appdown"
_RESULT_DIR = f"{RESULTS_DIR}/appdown"
STARTUP_FILE = "startup.json"
LOG_FILE = "app.log"
_POLL_SECONDS = 2.0

type StartupState = Literal["started", "crashed", "not_runnable"]


# ---- the sandbox run -----------------------------------------------------------------------------------------


def _probe_function(url: str) -> str:
    quoted = shlex.quote(url)
    return (
        "probe() {\n"
        "  if command -v curl >/dev/null 2>&1; then curl -s -o /dev/null -m 3 -w '%{http_code}' "
        + quoted
        + "\n"
        "  elif command -v python3 >/dev/null 2>&1; then python3 -c 'import sys,urllib.request as r,urllib.error as e\n"
        "try: print(r.urlopen(sys.argv[1],timeout=3).status)\n"
        "except e.HTTPError as x: print(x.code)\n"
        "except Exception: print(0)' " + quoted + "\n"
        "  elif command -v wget >/dev/null 2>&1; then wget -q -O /dev/null -T 3 "
        + quoted
        + " && echo 200 || echo 0\n"
        "  else echo 0; fi\n"
        "}\n"
    )


def startup_request(profile: PreviewProfile, timeout_s: int) -> RunRequest:
    """The sandbox run that starts the app from `base/` and says whether it came up.

    The app starts in the background in the test container (no network, loopback only); the run waits up to
    WAIT_FOR_APP_SECONDS for the app's first page to answer below 500 and writes `startup.json` (`started`, or
    `crashed` with the exit code when the process died or never answered) and `app.log`.
    """
    url = profile.url + profile.paths[0]
    test = (
        f"mkdir -p {_RESULT_DIR}\n"
        + _probe_function(url)
        + f"{{ {profile.start} ; }} > {_RESULT_DIR}/{LOG_FILE} 2>&1 &\n"
        "APP=$!\nN=0\nCODE=0\n"
        f"while [ $N -lt {WAIT_FOR_APP_SECONDS} ]; do\n"
        "  kill -0 $APP 2>/dev/null || break\n"
        "  CODE=$(probe)\n"
        '  case "$CODE" in [1-4][0-9][0-9]) break ;; esac\n'
        "  N=$((N+1)); sleep 1\n"
        "done\n"
        'case "$CODE" in\n'
        f'  [1-4][0-9][0-9]) printf \'{{"state":"started","status":%s}}\' "$CODE" > {_RESULT_DIR}/{STARTUP_FILE} ;;\n'
        "  *)\n"
        "    if kill -0 $APP 2>/dev/null; then ALIVE=1; EXIT=-1; else ALIVE=0; wait $APP; EXIT=$?; fi\n"
        f'    printf \'{{"state":"crashed","alive":%s,"exit_code":%s,"status":%s}}\' "$ALIVE" "$EXIT" "$CODE" > {_RESULT_DIR}/{STARTUP_FILE} ;;\n'
        "esac\n"
        "kill $APP 2>/dev/null\nexit 0\n"
    )
    return RunRequest(
        side="base",
        image=profile.image,
        install=profile.install,
        test=test,
        timeout_s=timeout_s,
        result_globs=[f"{_RESULT_REL}/{STARTUP_FILE}", f"{_RESULT_REL}/{LOG_FILE}"],
    )


@dataclass(frozen=True)
class StartupResult:
    """What starting the commit in the sandbox came to. `log` is redacted and cut."""

    state: StartupState
    detail: str
    log: str = ""


def startup_result(status: RunStatus) -> StartupResult:
    """Read a finished startup run: it started, it crashed (with the log), or it could not be run at all."""
    if status.error:
        return StartupResult(
            "not_runnable", f"the sandbox could not run the app: {policy.redact(status.error)[:300]}"
        )
    if status.phase == "install":
        why = "timed out" if status.timed_out else f"failed with exit code {status.install_exit_code}"
        return StartupResult(
            "not_runnable", f"installing the app's dependencies {why}", _log_of(status.output_tail)
        )
    files = {f.path: f.content for f in status.result_files}
    raw = files.get(f"{_RESULT_REL}/{STARTUP_FILE}")
    if raw is None:
        why = "the run timed out" if status.timed_out else f"exit code {status.exit_code}"
        return StartupResult(
            "not_runnable", f"the startup run left no result ({why})", _log_of(status.output_tail)
        )
    try:
        data = json.loads(raw)
        state = data["state"]
    except (ValueError, KeyError, TypeError):
        return StartupResult("not_runnable", "the startup run's result is not valid")
    log = _log_of(files.get(f"{_RESULT_REL}/{LOG_FILE}", ""))
    if state == "started":
        return StartupResult("started", f"the app started and answered {data.get('status')}", log)
    if state == "crashed":
        if data.get("alive"):
            detail = f"the app ran but never answered below 500 within {WAIT_FOR_APP_SECONDS} s (last status {data.get('status')})"
        else:
            detail = f"the app exited with code {data.get('exit_code')}"
        return StartupResult("crashed", detail, log)
    return StartupResult("not_runnable", "the startup run's result is not valid")


def _log_of(text: str) -> str:
    return policy.redact(text)[-LOG_CHARS:]


# ---- comparing the failures ----------------------------------------------------------------------------------

_ERROR_CLASS = re.compile(r"\b([A-Z][A-Za-z0-9_]*(?:Error|Exception|Exit|Panic)|panic|OOMKilled)\b")
_FRAME = re.compile(
    r"""File "(?P<py>[^"]+)", line \d+|(?P<any>[\w./\\-]+\.(?:py|js|mjs|ts|tsx|jsx|java|kt|go|rb|php|cs|rs)):\d+"""
)
_NEEDS_SERVICE = re.compile(
    r"ECONNREFUSED|Connection refused|ConnectionRefusedError|could not connect to server|"
    r"Name or service not known|getaddrinfo|Temporary failure in name resolution|NoRouteToHost|"
    r"connection to .{0,80} refused|Can't connect to",
    re.IGNORECASE,
)
_MISSING_CONFIG = re.compile(
    r"KeyError: ['\"][A-Z][A-Z0-9_]{2,}['\"]|\b[A-Z][A-Z0-9_]{3,}\b[^\n]{0,40}\b(?:is not set|is required|is missing|not defined)\b"
    r"|(?:environment variable|env var|secret|setting)[^\n]{0,60}\b(?:not set|missing|required|undefined)\b",
)


@dataclass(frozen=True)
class FailureSignature:
    """The error classes and the source files a failure text names."""

    classes: frozenset[str] = field(default_factory=frozenset)
    files: frozenset[str] = field(default_factory=frozenset)


def signature_of(texts: Sequence[str]) -> FailureSignature:
    """Error classes (`ValueError`, `panic`...) and frame file names (`app.py`) found in the texts."""
    classes: set[str] = set()
    files: set[str] = set()
    for text in texts:
        classes.update(m.group(1).lower() for m in _ERROR_CLASS.finditer(text))
        for frame in _FRAME.finditer(text):
            name = frame.group("py") or frame.group("any")
            files.add(name.replace("\\", "/").rsplit("/", 1)[-1].lower())
    return FailureSignature(frozenset(classes), frozenset(files))


def same_failure(evidence: Sequence[str], log: str) -> bool:
    """Does the sandbox's startup log fail like the incident's evidence?

    With error classes on both sides they must share one; otherwise the stack frames must share a source file.
    """
    seen, got = signature_of(evidence), signature_of([log])
    if seen.classes and got.classes:
        return bool(seen.classes & got.classes)
    return bool(seen.files & got.files)


def not_runnable_reason(log: str) -> str | None:
    """Why a crash in the sandbox says nothing about the code: it needs a service or a setting the sandbox lacks."""
    if _NEEDS_SERVICE.search(log):
        return "the app needs a service (a database or another host) that the sandbox does not have"
    if _MISSING_CONFIG.search(log):
        return "the app needs a setting or secret that the sandbox does not have"
    return None


_CAUSES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        _NEEDS_SERVICE,
        "a dependency (database, cache or another service) is unreachable from the deployed app",
    ),
    (_MISSING_CONFIG, "a required setting or secret is missing or wrong in the deployed environment"),
    (
        re.compile(
            r"out of memory|MemoryError|OOMKilled|Killed\b|exit code 137|heap out of memory", re.IGNORECASE
        ),
        "the app ran out of memory or was killed by the platform",
    ),
    (
        re.compile(r"certificate|SSL|x509|TLS handshake|CERTIFICATE_VERIFY_FAILED", re.IGNORECASE),
        "a certificate or TLS problem",
    ),
    (
        re.compile(r"no space left|Permission denied|EACCES|Read-only file system", re.IGNORECASE),
        "a disk space or file permission problem on the host",
    ),
    (
        re.compile(r"address already in use|EADDRINUSE", re.IGNORECASE),
        "the port is already taken on the host",
    ),
)
_NO_CAUSE = (
    "the logs show no code error: check the platform's events and the latest configuration or secret changes"
)


def likely_causes(texts: Sequence[str]) -> list[str]:
    """Plain-language hints for the people who run the environment, read from the log lines."""
    joined = "\n".join(texts)
    found = [hint for pattern, hint in _CAUSES if pattern.search(joined)]
    return found or [_NO_CAUSE]


def error_signature_of(evidence: Sequence[str], log: str) -> str:
    """A short stable signature of the failure: the first error class and the first source file named."""
    for source in ([log], list(evidence)):
        sig = _first(source)
        if sig:
            return sig
    return "app does not start"


def _first(texts: Sequence[str]) -> str:
    joined = "\n".join(texts)
    cls = _ERROR_CLASS.search(joined)
    frame = _FRAME.search(joined)
    parts = [cls.group(1)] if cls else []
    if frame:
        parts.append("at " + (frame.group("py") or frame.group("any")).replace("\\", "/").rsplit("/", 1)[-1])
    return " ".join(parts)


# ---- the diagnosis -------------------------------------------------------------------------------------------


class AppDownEnv(Protocol):
    """What the diagnosis reads from the database (a fake in unit tests)."""

    async def preview_profile(self, work_item_id: uuid.UUID) -> PreviewProfile | None:
        """The repository's preview/run profile, if it has a valid one."""
        ...

    async def last_deployed_sha(self, work_item_id: uuid.UUID) -> str | None:
        """The commit of the latest deployment the service recorded for the item's repository and environment."""
        ...

    async def base_commit(self, work_item_id: uuid.UUID) -> str | None:
        """The commit the item's workspace `base/` is at."""
        ...

    async def git_source(self, work_item_id: uuid.UUID, ref: str) -> GitSource | FixtureSource | None:
        """Where the repository's workspaces are filled from, at `ref`; None when there is no source."""
        ...

    async def set_base_commit(self, work_item_id: uuid.UUID, commit: str) -> None:
        """Record the commit `base/` is at again."""
        ...


@dataclass(frozen=True)
class Diagnosis:
    """The result of trying the deployed commit in the sandbox.

    `verdict`: `same_crash` (a code issue), `started` (an environment issue), `other` (crashed differently, or
    could not be run: the code-level path; `result.detail` says why).
    """

    verdict: Literal["same_crash", "started", "other"]
    commit: str | None
    commit_source: str
    result: StartupResult | None
    note: str = ""


class WorkspaceRestoreError(Exception):
    """The workspace could not be put back on the base branch after trying the deployed commit."""


async def deployed_commit(env: AppDownEnv, work_item_id: uuid.UUID, probe: Probe) -> tuple[str | None, str]:
    """The deployed commit and where we learned it: the version page, the last recorded deploy, the base head."""
    shown = commit_from_version(probe.version_text)
    if shown:
        return shown, "the app's version URL"
    recorded = await env.last_deployed_sha(work_item_id)
    if recorded:
        return recorded, "the last deployment the service recorded for this repository and environment"
    return await env.base_commit(work_item_id), "the head of the base branch (nothing says what is deployed)"


async def diagnose(
    *,
    sandbox: SandboxClient,
    env: AppDownEnv,
    work_item_id: uuid.UUID,
    base_branch: str,
    probe: Probe,
    evidence: Sequence[str],
    timeout_s: int,
    poll_seconds: float = _POLL_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> Diagnosis:
    """Start the deployed commit in the sandbox and compare the outcome with the incident's evidence.

    Raises:
        WorkspaceRestoreError: The workspace was moved to the deployed commit and could not be moved back.
    """
    commit, how = await deployed_commit(env, work_item_id, probe)
    profile = await env.preview_profile(work_item_id)
    if profile is None:
        return Diagnosis(
            "other", commit, how, None, "the repository has no preview/run profile (`repo set-preview`)"
        )

    base = await env.base_commit(work_item_id)
    swapped = False
    note = ""
    if commit and base and not base.startswith(commit) and not commit.startswith(base):
        source = await env.git_source(work_item_id, commit)
        if isinstance(source, GitSource):
            try:
                await sandbox.fetch(work_item_id, source)
                swapped = True
            except SandboxError as exc:
                note = (
                    f"commit {commit[:12]} could not be fetched ({exc.code}); the base branch head was used"
                )
                commit = base
            except SandboxUnavailable:
                note = f"commit {commit[:12]} could not be fetched (the sandbox was not available); the base branch head was used"
                commit = base
        else:
            note = "this repository's source cannot give an older commit; the workspace's commit was used"
            commit = base
    elif base and commit is None:
        commit = base
    try:
        try:
            run_id = await sandbox.start_run(work_item_id, startup_request(profile, timeout_s))
            status = await _wait(sandbox, run_id, timeout_s + 30, poll_seconds, sleep)
        except SandboxError as exc:
            why = (
                "the image is not one the sandbox can run"
                if exc.code == "unknown_image"
                else f"the sandbox refused the run ({exc.code})"
            )
            return Diagnosis("other", commit, how, StartupResult("not_runnable", why), note)
        except SandboxUnavailable:
            return Diagnosis(
                "other",
                commit,
                how,
                StartupResult("not_runnable", "the sandbox was not available"),
                note,
            )
        except TimeoutError:
            return Diagnosis(
                "other",
                commit,
                how,
                StartupResult("not_runnable", "the startup run did not finish in time"),
                note,
            )
    finally:
        if swapped:
            await _restore(sandbox, env, work_item_id, base_branch)

    result = startup_result(status)
    if result.state == "started":
        return Diagnosis("started", commit, how, result, note)
    if result.state == "crashed":
        reason = not_runnable_reason(result.log)
        if reason is not None:
            return Diagnosis("other", commit, how, StartupResult("not_runnable", reason, result.log), note)
        if same_failure(evidence, result.log):
            return Diagnosis("same_crash", commit, how, result, note)
        return Diagnosis(
            "other", commit, how, result, note or "it crashed in the sandbox, but not like the incident says"
        )
    return Diagnosis("other", commit, how, result, note)


async def _wait(
    sandbox: SandboxClient,
    run_id: str,
    limit_s: float,
    poll: float,
    sleep: Callable[[float], Awaitable[None]],
) -> RunStatus:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit_s
    while True:
        status = await sandbox.get_run(run_id)
        if status.status == "finished":
            return status
        if loop.time() >= deadline:
            raise TimeoutError("the startup run did not finish")
        await sleep(poll)


async def _restore(
    sandbox: SandboxClient, env: AppDownEnv, work_item_id: uuid.UUID, base_branch: str
) -> None:
    try:
        source = await env.git_source(work_item_id, base_branch)
        if not isinstance(source, GitSource):
            raise WorkspaceRestoreError("no source to restore from")
        fetched = await sandbox.fetch(work_item_id, source)
        await env.set_base_commit(work_item_id, fetched.base_commit)
    except (SandboxError, SandboxUnavailable, ValidationError) as exc:
        raise WorkspaceRestoreError(str(exc)) from exc


class DbAppDownEnv:
    """`AppDownEnv` over the database: the repository's preview profile, deployment history and workspace row."""

    def __init__(self, factory: async_sessionmaker[AsyncSession], *, allow_fixtures: bool = False) -> None:
        self._factory = factory
        self._allow_fixtures = allow_fixtures

    async def preview_profile(self, work_item_id: uuid.UUID) -> PreviewProfile | None:
        async with self._factory() as session:
            stored = await screenshots_repo.preview_of(session, work_item_id)
        if stored is None:
            return None
        try:
            return PreviewProfile.model_validate(stored)
        except ValidationError:
            return None

    async def last_deployed_sha(self, work_item_id: uuid.UUID) -> str | None:
        async with self._factory() as session:
            item = await session.get(WorkItem, work_item_id)
            if item is None or item.repository_id is None:
                return None
            query = (
                sa.select(StageRun.result["head_sha"].astext)
                .join(WorkItem, WorkItem.id == StageRun.work_item_id)
                .where(
                    WorkItem.repository_id == item.repository_id,
                    StageRun.stage == Stage.DEPLOY_CHECKER.value,
                    StageRun.status == StageRunStatus.SUCCEEDED.value,
                    StageRun.result["kind"].astext == "deployed",
                )
                .order_by(StageRun.finished_at.desc().nulls_last())
                .limit(1)
            )
            if item.environment is None:
                query = query.where(WorkItem.environment.is_(None))
            else:
                query = query.where(WorkItem.environment == item.environment)
            return await session.scalar(query)

    async def base_commit(self, work_item_id: uuid.UUID) -> str | None:
        async with self._factory() as session:
            row = await workspaces_repo.get(session, work_item_id)
            return row.base_commit if row is not None else None

    async def git_source(self, work_item_id: uuid.UUID, ref: str) -> GitSource | FixtureSource | None:
        async with self._factory() as session:
            item = await session.get(WorkItem, work_item_id)
            repository = (
                await session.get(Repository, item.repository_id)
                if item is not None and item.repository_id is not None
                else None
            )
        if repository is None:
            return None
        try:
            return source_for(repository.source, ref, allow_fixtures=self._allow_fixtures)
        except WorkspaceError:
            return None

    async def set_base_commit(self, work_item_id: uuid.UUID, commit: str) -> None:
        async with self._factory() as session, session.begin():
            await workspaces_repo.set_base_commit(session, work_item_id, commit)
