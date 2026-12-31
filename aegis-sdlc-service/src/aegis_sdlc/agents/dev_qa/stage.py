"""The tester: detect how to build the repository, run its tests on the work tree and on base, and judge the difference.

When the repository has a preview profile and the change passes, it also screenshots the app built from base and
from the change (`workspace/preview.py`); the screenshots never change the verdict.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import Screenshot, TestRun
from aegis_sdlc.pipeline.base import StageContext
from aegis_sdlc.pipeline.outcomes import CannotRun, Passed, StageOutcome, TestsFailed
from aegis_sdlc.repositories import screenshots as screenshots_repo
from aegis_sdlc.repositories import test_runs as runs_repo
from aegis_sdlc.sandbox.client import SandboxClient, SandboxError
from aegis_sdlc.sandbox.models import RunStatus
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.compare import MAX_LISTED, Declared, compare, reproduction_status
from aegis_sdlc.workspace.detect import BuildPlan, CannotDetect, detect
from aegis_sdlc.workspace.lifecycle import ensure_workspace
from aegis_sdlc.workspace.preview import PreviewProfile, Screen, preview_request, screens_of, unavailable
from aegis_sdlc.workspace.repo_files import WorkspaceRepoFiles
from aegis_sdlc.workspace.reproduction import build_failed_on_added, declared_go_tests
from aegis_sdlc.workspace.results import (
    SUITE_ID,
    TestResults,
    exit_code_results,
    parse_go_json,
    parse_junit,
)
from aegis_sdlc.workspace.runplan import run_request
from aegis_sdlc.workspace.tools import WorkspaceTools

type ToolsFactory = Callable[[uuid.UUID], WorkspaceTools]
type Side = Literal["base", "work"]

logger = logging.getLogger(__name__)

POLL_INTERVAL_S = 5.0
_STATUSES = ("passed", "failed", "error", "skipped")


class SandboxRunError(Exception):
    """sandboxd could not carry a run out (an image it could not start, a workspace deleted underneath it)."""


@dataclass(frozen=True)
class _Executed:
    results: TestResults
    install_failed: bool
    output_tail: str = ""
    exit_code: int | None = None


@dataclass(frozen=True)
class RedCheck:
    """The RED gate's verdict. `output` is the redacted tail of the run's output."""

    verdict: Literal["red", "green", "broken", "cannot_run"]
    detail: str
    output: str = ""
    failing: tuple[str, ...] = ()


def _results_of(plan: BuildPlan, status: RunStatus) -> tuple[TestResults, bool]:
    """Parse what a finished run left behind. Returns the results and whether the install step failed."""
    if status.phase == "install":
        # the run stopped in the install step: a timeout is a timeout, anything else a failed install
        return TestResults(timed_out=status.timed_out), not status.timed_out
    contents = [f.content for f in status.result_files]
    if plan.result_format == "junit":
        return parse_junit(contents, timed_out=status.timed_out), False
    if plan.result_format == "go-json":
        return parse_go_json("\n".join(contents), timed_out=status.timed_out), False
    return exit_code_results(status.exit_code, timed_out=status.timed_out), False


def _summary(results: TestResults, install_failed: bool) -> dict[str, JsonValue]:
    counts: dict[str, JsonValue] = {s: sum(1 for v in results.tests.values() if v == s) for s in _STATUSES}
    failing: list[JsonValue] = list(sorted(results.failing)[:MAX_LISTED])
    return {
        "counts": counts,
        "failing": failing,
        "install_failed": install_failed,
        "collection_error": results.collection_error,
        "unreadable_reports": results.unreadable,
    }


NO_TEST_ADDED = "the change adds no unit test for the fix"
TESTS_DO_NOT_FAIL_ON_BASE = "the tests this change added do not fail on the unchanged code"


class TesterStage:
    """Runs the repository's tests on the work tree and on base and reports `passed`, `tests_failed` or `cannot_run`.

    Args:
        sandbox: The sandbox plane.
        factory: Session factory (the stage stores its plan and its runs).
        tools_factory: Builds the workspace tools for a work item; detection reads files through them.
        settings: Timeouts and whether fixture sources are allowed.
        poll_interval_s: Seconds between status polls of a running run.
    """

    __test__ = False  # not a pytest class, despite the name

    stage = Stage.TESTER

    def __init__(
        self,
        sandbox: SandboxClient,
        factory: async_sessionmaker[AsyncSession],
        tools_factory: ToolsFactory,
        settings: Settings,
        *,
        poll_interval_s: float = POLL_INTERVAL_S,
    ) -> None:
        self._sandbox = sandbox
        self._factory = factory
        self._tools_factory = tools_factory
        self._settings = settings
        self._poll = poll_interval_s

    async def run(self, ctx: StageContext) -> StageOutcome:
        """Run the stage.

        Raises:
            TimeoutError: A run did not finish within the stage deadline.
            SandboxRunError: sandboxd could not carry a run out.
        """
        item_id = ctx.work_item.id
        deadline = asyncio.get_running_loop().time() + self._settings.stage_timeout_seconds
        base_commit = await ensure_workspace(
            self._factory,
            self._sandbox,
            work_item_id=item_id,
            allow_fixtures=self._settings.sandbox_allow_fixtures,
        )
        async with self._factory() as session:
            override = await runs_repo.build_override_of(session, item_id)
        try:
            detection = await detect(WorkspaceRepoFiles(self._tools_factory(item_id)), override)
        except ValidationError:
            return CannotRun(
                question="The build override stored for this repository is not valid. "
                "Which image, install and test commands should be used?"
            )
        if isinstance(detection, CannotDetect):
            return CannotRun(question=detection.question)
        async with self._factory() as session, session.begin():
            await runs_repo.set_build_plan(session, item_id, detection.model_dump(mode="json"))
        tools = self._tools_factory(item_id)
        added = await tools.added_test_files()
        declared = await self._declared(detection, tools, added)
        if declared is not None:
            # a Go file that declares no test (a helper) is not a test the change added
            added = [path for path in added if declared.get(path)]
        if not added:
            return TestsFailed(new_failures=[], summary=NO_TEST_ADDED)
        try:
            work = await self._execute(ctx, detection, "work", base_commit, deadline)
            base = await self._base(ctx, detection, base_commit, deadline)
        except SandboxError as exc:
            if exc.code == "unknown_image":
                return CannotRun(
                    question=f"The image {detection.image_key!r} is not one this service can run. "
                    "Which image should be used?"
                )
            raise
        verdict = compare(
            base.results,
            work.results,
            added,
            detection.result_format,
            work.install_failed,
            base_install_failed=base.install_failed,
            declared=declared,
        )
        if not isinstance(verdict, Passed):
            return verdict
        # the added tests pass on the change; they must fail on the unchanged code
        outcome = await self._fail_on_base(
            ctx, detection, added, base_commit, deadline, verdict, tools, base, declared
        )
        if isinstance(outcome, Passed):
            await self._screenshots(ctx, deadline)
        return outcome

    async def _screenshots(self, ctx: StageContext, deadline: float) -> None:
        """Screenshot the configured pages of the app built from base and from the change, if the repository says how.

        Evidence for people only: whatever goes wrong (an invalid profile, an image sandboxd does not know, an app
        that does not start, the stage deadline) is written on the rows, and the verdict stays as it was.
        """
        item_id = ctx.work_item.id
        async with self._factory() as session:
            stored = await screenshots_repo.preview_of(session, item_id)
        if stored is None:
            return
        try:
            profile = PreviewProfile.model_validate(stored)
        except ValidationError:
            logger.warning("the preview profile of work item %s is not valid; no screenshots", item_id)
            return
        sides: tuple[Side, ...] = ("base", "work")
        for side in sides:
            screens = await self._preview(item_id, profile, side, deadline)
            async with self._factory() as session, session.begin():
                await screenshots_repo.add_all(
                    session,
                    [
                        Screenshot(
                            work_item_id=item_id,
                            stage_run_id=ctx.stage_run_id,
                            side=side,
                            ordinal=screen.ordinal,
                            page_path=screen.path,
                            page_status=screen.page_status,
                            title=screen.title,
                            error=None if screen.error is None else policy.redact(screen.error),
                            png=screen.png,
                            sha256=screen.sha256,
                        )
                        for screen in screens
                    ],
                )

    async def _preview(
        self, item_id: uuid.UUID, profile: PreviewProfile, side: Side, deadline: float
    ) -> list[Screen]:
        try:
            run_id = await self._sandbox.start_run(
                item_id, preview_request(profile, side, self._settings.test_run_timeout_seconds)
            )
            status = await self._wait(run_id, deadline)
        except SandboxError as exc:
            if exc.code == "unknown_image":
                return unavailable(profile, f"the image {profile.image!r} is not one this service can run")
            return unavailable(profile, f"the sandbox refused the preview run ({exc.code})")
        except TimeoutError:
            return unavailable(profile, "the stage deadline passed before the screenshots were taken")
        return screens_of(profile, status)

    async def _declared(self, plan: BuildPlan, tools: WorkspaceTools, added: list[str]) -> Declared | None:
        """The test names each added file declares, for the stacks whose results do not name files."""
        if plan.result_format != "go-json":
            return None
        return await declared_go_tests(WorkspaceRepoFiles(tools), added)

    async def _fail_on_base(
        self,
        ctx: StageContext,
        plan: BuildPlan,
        added: list[str],
        base_commit: str,
        deadline: float,
        passed: Passed,
        tools: WorkspaceTools,
        base: _Executed,
        declared: Declared | None,
    ) -> StageOutcome:
        """Run the added tests on base code plus only those files; `passed` is returned when they all fail there."""
        try:
            async with tools.base_with_files(added):
                ran = await self._execute(ctx, plan, "work", base_commit, deadline, record=False)
        except SandboxError as exc:
            if exc.code == "unknown_image":
                return CannotRun(
                    question=f"The image {plan.image_key!r} is not one this service can run. "
                    "Which image should be used?"
                )
            raise
        if ran.install_failed or ran.results.timed_out:
            why = "installing the dependencies failed" if ran.install_failed else "the run timed out"
            return TestsFailed(
                new_failures=[],
                summary=f"The tests this change added could not be run on the unchanged code: {why}.",
            )
        # base without the added files built and ran its tests, so a build that fails with them is theirs
        base_builds = (
            not base.install_failed
            and not base.results.timed_out
            and not base.results.collection_error
            and bool(base.results.tests)
        )
        if ran.results.collection_error or build_failed_on_added(
            plan.stack, ran.output_tail, ran.exit_code, added, base_builds=base_builds
        ):
            # work builds them, so on the unchanged code they cannot be built: that is the expected RED. It
            # only counts when the unchanged code builds without them; a break that was already there is not it
            if base_builds or plan.result_format == "exit-code":
                return passed
            return TestsFailed(
                new_failures=[],
                summary="The tests this change added could not be judged on the unchanged code: it does not "
                "build or run its own tests without them either.",
            )
        results = ran.results
        if plan.result_format == "exit-code":
            if SUITE_ID in results.failing:
                return passed
            passing = list(added)
        else:
            status = reproduction_status(results, added, declared)
            passing = [entry for entry, state in status.items() if state != "failing"]
            if not passing:
                return passed
        return TestsFailed(
            new_failures=passing,
            summary=f"{TESTS_DO_NOT_FAIL_ON_BASE}: {', '.join(passing[:5])}. A test for the fix must fail "
            "before the change and pass after it.",
        )

    async def red_check(self, ctx: StageContext, test_files: list[str]) -> RedCheck:
        """The RED gate: run the suite on the work tree (QA's new test, production code unchanged).

        `red` means every reproduction test fails; `green` that they all pass (nothing reproduced);
        `broken` that the test did not run, did not build, or only some of it failed; `cannot_run` that
        the repository's tests cannot be run at all and a person must say how.

        Raises:
            TimeoutError: The run did not finish within the stage deadline.
            SandboxRunError: sandboxd could not carry the run out.
        """
        item_id = ctx.work_item.id
        deadline = asyncio.get_running_loop().time() + self._settings.stage_timeout_seconds
        base_commit = await ensure_workspace(
            self._factory,
            self._sandbox,
            work_item_id=item_id,
            allow_fixtures=self._settings.sandbox_allow_fixtures,
        )
        async with self._factory() as session:
            override = await runs_repo.build_override_of(session, item_id)
        try:
            detection = await detect(WorkspaceRepoFiles(self._tools_factory(item_id)), override)
        except ValidationError:
            return RedCheck(
                "cannot_run",
                "The build override stored for this repository is not valid. "
                "Which image, install and test commands should be used?",
            )
        if isinstance(detection, CannotDetect):
            return RedCheck("cannot_run", detection.question)
        try:
            ran = await self._execute(ctx, detection, "work", base_commit, deadline)
        except SandboxError as exc:
            if exc.code == "unknown_image":
                return RedCheck(
                    "cannot_run",
                    f"The image {detection.image_key!r} is not one this service can run. Which image should be used?",
                )
            raise
        results = ran.results
        if ran.install_failed:
            return RedCheck(
                "cannot_run", "Installing the dependencies failed, so no test can run.", ran.output_tail
            )
        if build_failed_on_added(
            detection.stack, ran.output_tail, ran.exit_code, test_files, base_builds=False
        ):
            return RedCheck("red", "The new test does not compile on the unchanged code.", ran.output_tail)
        if results.collection_error:
            return RedCheck("broken", "The tests could not be collected or built.", ran.output_tail)
        if results.timed_out:
            return RedCheck("broken", "The run timed out.", ran.output_tail)
        if detection.result_format == "exit-code":
            if SUITE_ID in results.failing:
                return RedCheck(
                    "red", "The test command fails (it reports only an exit status).", ran.output_tail
                )
            return RedCheck("green", "The test command passes with the new test.", ran.output_tail)
        declared = await self._declared(detection, self._tools_factory(item_id), test_files)
        status = reproduction_status(results, test_files, declared)
        failing = [e for e, s in status.items() if s == "failing"]
        missing = [e for e, s in status.items() if s == "missing"]
        if missing:
            return RedCheck(
                "broken",
                f"No result was reported for {', '.join(missing[:5])}: the test did not run (or was skipped).",
                ran.output_tail,
                tuple(failing),
            )
        if failing and len(failing) == len(status):
            return RedCheck(
                "red", f"{len(failing)} reproduction test(s) fail.", ran.output_tail, tuple(failing)
            )
        if failing:
            passing = [e for e, s in status.items() if s == "passing"]
            return RedCheck(
                "broken",
                f"Only some reproduction tests fail; these pass on unchanged code: {', '.join(passing[:5])}.",
                ran.output_tail,
                tuple(failing),
            )
        return RedCheck("green", "The reproduction test(s) pass on unchanged code.", ran.output_tail)

    async def _base(self, ctx: StageContext, plan: BuildPlan, base_commit: str, deadline: float) -> _Executed:
        async with self._factory() as session:
            cached = await runs_repo.cached_base(
                session, ctx.work_item.id, base_commit, plan.model_dump(mode="json")
            )
        if cached is not None and cached.results is not None:
            return _Executed(
                TestResults.model_validate(cached.results), cached.summary.get("install_failed") is True
            )
        return await self._execute(ctx, plan, "base", base_commit, deadline)

    async def _execute(
        self,
        ctx: StageContext,
        plan: BuildPlan,
        side: Side,
        base_commit: str,
        deadline: float,
        *,
        record: bool = True,
    ) -> _Executed:
        item_id = ctx.work_item.id
        started = datetime.now(UTC)
        run_id = await self._sandbox.start_run(
            item_id, run_request(plan, side, self._settings.test_run_timeout_seconds)
        )
        status = await self._wait(run_id, deadline)
        results, install_failed = _results_of(plan, status)
        if record:
            async with self._factory() as session, session.begin():
                revision = (
                    await runs_repo.latest_revision_number(session, item_id) if side == "work" else None
                )
                session.add(
                    TestRun(
                        work_item_id=item_id,
                        stage_run_id=ctx.stage_run_id,
                        side=side,
                        base_commit=base_commit,
                        revision_number=revision,
                        plan=plan.model_dump(mode="json"),
                        status="error" if status.error else "finished",
                        install_exit_code=status.install_exit_code,
                        exit_code=status.exit_code,
                        timed_out=status.timed_out,
                        summary=_summary(results, install_failed),
                        results=results.model_dump(mode="json"),
                        output_tail=policy.redact(status.output_tail),
                        started_at=started,
                        finished_at=datetime.now(UTC),
                    )
                )
        if status.error:
            raise SandboxRunError(status.error)
        return _Executed(results, install_failed, policy.redact(status.output_tail), status.exit_code)

    async def _wait(self, run_id: str, deadline: float) -> RunStatus:
        loop = asyncio.get_running_loop()
        while True:
            status = await self._sandbox.get_run(run_id)
            if status.status == "finished":
                return status
            if loop.time() >= deadline:
                raise TimeoutError("the test run did not finish within the stage deadline")
            await asyncio.sleep(self._poll)
