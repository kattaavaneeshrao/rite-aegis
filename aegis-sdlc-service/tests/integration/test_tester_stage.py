"""The tester stage on the real database and the fake sandbox, with scripted runs for every outcome."""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.dev_qa.stage import SandboxRunError, TesterStage
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, StageRunStatus
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.models.tables import Repository, Screenshot, StageRun, TestRun, WorkItem
from aegis_sdlc.pipeline.base import PreviousOutcome, StageContext, WorkItemSnapshot
from aegis_sdlc.pipeline.outcomes import (
    CannotRun,
    Passed,
    StageOutcome,
    TestsFailed,
)
from aegis_sdlc.sandbox.client import SandboxError
from aegis_sdlc.sandbox.models import ResultFile, RunRequest, RunStatus
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.harness import Harness
from tests.fakes.sandbox import SEED_COMMIT, FakeSandboxClient
from tests.fakes.stages import ScriptedStages

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]

TREE = {"requirements.txt": "", "test_calc.py": "def test_x():\n    pass\n"}
THREE = {"calc::a": "passed", "calc::b": "passed", "calc::c": "passed"}
OVERRIDE: dict[str, JsonValue] = {
    "image": "python-3.12",
    "install": None,
    "test": "make test",
    "format": "exit-code",
}


def junit(tests: dict[str, str]) -> str:
    cases = []
    for test_id, status in tests.items():
        suite, _, name = test_id.partition("::")
        inner = {
            "passed": "",
            "failed": "<failure message='boom'/>",
            "error": "<error message='boom'/>",
            "skipped": "<skipped/>",
        }[status]
        cases.append(f"<testcase classname='{suite}' name='{name}'>{inner}</testcase>")
    return f"<testsuites><testsuite name='pytest'>{''.join(cases)}</testsuite></testsuites>"


def finished(tests: dict[str, str] | None = None, *, exit_code: int = 0) -> RunStatus:
    files = [] if tests is None else [ResultFile(path=".sdlc-results/junit.xml", content=junit(tests))]
    return RunStatus(status="finished", phase="done", exit_code=exit_code, result_files=files)


ADDED_TEST = "tests/test_added.py"
ADDED_ID = "tests.test_added::test_new"
# the added test run on the unchanged code: it fails there (the exit code covers exit-code plans)
RED = RunStatus(
    status="finished",
    phase="done",
    exit_code=1,
    result_files=[ResultFile(path=".sdlc-results/junit.xml", content=junit({ADDED_ID: "failed"}))],
)
GREEN_ON_BASE = RunStatus(
    status="finished",
    phase="done",
    exit_code=0,
    result_files=[ResultFile(path=".sdlc-results/junit.xml", content=junit({ADDED_ID: "passed"}))],
)


def with_added_test(status: RunStatus) -> RunStatus:
    """The same run result with the change's added test reported as passed."""
    files = [
        ResultFile(
            path=f.path,
            content=f.content.replace(
                "</testsuite>", "<testcase classname='tests.test_added' name='test_new'/></testsuite>"
            ),
        )
        for f in status.result_files
    ]
    return status.model_copy(update={"result_files": files})


INSTALL_FAILED = RunStatus(status="finished", phase="install", install_exit_code=1, output_tail="no network")


class Sandbox(FakeSandboxClient):
    """Can refuse a run, like sandboxd does for an image it does not know."""

    def __init__(self) -> None:
        super().__init__()
        self.refuse: SandboxError | None = None

    async def start_run(self, workspace_id: uuid.UUID, request: RunRequest) -> str:
        if self.refuse is not None:
            raise self.refuse
        return await super().start_run(workspace_id, request)


@pytest.fixture
def sandbox() -> Iterator[Sandbox]:
    fake = Sandbox()
    try:
        yield fake
    finally:
        fake.close()


@dataclass
class Rig:
    harness: Harness
    sandbox: Sandbox
    item_id: uuid.UUID
    tester: TesterStage
    stage_run_id: uuid.UUID

    def add_test(self, *, present: bool = True) -> None:
        """Put the test file the change adds in (or take it out of) the work tree."""
        path = self.sandbox.workspace_dir(self.item_id) / "work" / ADDED_TEST
        if present:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("def test_new():\n    assert 1 + 1 == 2\n")
        else:
            path.unlink(missing_ok=True)

    async def changed(self) -> list[str]:
        """The paths the work tree differs from base by."""
        tools = WorkspaceTools(self.sandbox, self.item_id, RepoPolicy())
        return [change.path for change in await tools.changed_files()]

    def context(self, *previous: StageOutcome) -> StageContext:
        item = WorkItemSnapshot(
            id=self.item_id,
            client_id="aegis",
            incident_id="INC-1",
            diagnosis_id="DIAG-1",
            plan_id="PLAN-1",
            repo_full_name="acme/shop",
            base_branch="main",
            acceptance_check="check",
            reproducible=None,
            branch_name=None,
            pr_number=None,
            pr_url=None,
        )
        return StageContext(
            stage=Stage.TESTER,
            stage_run_id=self.stage_run_id,
            attempt=1,
            round=1,
            work_item=item,
            previous_outcomes=tuple(PreviousOutcome(Stage.QA, 1, outcome) for outcome in previous),
        )

    async def run(
        self,
        *runs: RunStatus,
        previous: tuple[StageOutcome, ...] = (),
        added: bool = True,
        on_base: RunStatus = RED,
    ) -> StageOutcome:
        """Run the tester; `added` puts a new test file in the work tree, which `on_base` runs on base code."""
        self.add_test(present=added)
        self.sandbox.next_run_status = on_base
        if added and runs:
            runs = (with_added_test(runs[0]), *runs[1:])
        self.sandbox.run_queue.extend(runs)
        return await self.tester.run(self.context(*previous))

    async def rows(self) -> list[TestRun]:
        async with self.harness.factory() as session:
            found = await session.scalars(sa.select(TestRun).order_by(TestRun.started_at))
            return list(found.all())

    async def requests(self) -> list[tuple[str, str]]:
        return [(request.side, request.image) for _, request in self.sandbox.run_requests]


def _settings(settings: Settings, **update: int | bool) -> Settings:
    return settings.model_copy(
        update={"open_prs_per_repo_limit": 20, "sandbox_allow_fixtures": True, **update}
    )


async def _rig(
    harness_args: tuple[async_sessionmaker[AsyncSession], Settings, ScriptedStages],
    sandbox: Sandbox,
    tree: dict[str, str] | None = None,
    *,
    poll: float = 0.0,
    override: dict[str, JsonValue] | None = None,
) -> Rig:
    factory, settings, stages = harness_args
    harness = Harness(factory, settings, stages)
    item_id = await harness.accept()
    async with factory() as session, session.begin():
        await session.execute(
            sa.update(Repository).values(
                source="fixture:x", build_override=sa.null() if override is None else override
            )
        )
        stage_run = StageRun(
            work_item_id=item_id,
            stage="tester",
            round=1,
            status=StageRunStatus.RUNNING.value,
            dispatched_at=datetime.now(UTC),
        )
        session.add(stage_run)
        await session.flush()
        run_id = stage_run.id
    await sandbox.create_workspace(item_id)
    sandbox.seed(item_id, TREE if tree is None else tree)
    tester = TesterStage(
        sandbox,
        factory,
        lambda wid: WorkspaceTools(sandbox, wid, RepoPolicy()),
        settings,
        poll_interval_s=poll,
    )
    return Rig(harness, sandbox, item_id, tester, run_id)


@pytest.fixture
async def rig(
    seeded: str,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    sandbox: Sandbox,
) -> Rig:
    return await _rig((session_factory, _settings(settings), ScriptedStages()), sandbox)


async def test_green_work_and_base_pass_and_both_runs_are_stored(rig: Rig) -> None:
    outcome = await rig.run(finished(THREE), finished(THREE))

    assert isinstance(outcome, Passed) and "All green: 4 tests" in outcome.summary
    first, second = await rig.rows()
    assert (first.side, second.side) == ("work", "base")
    assert (first.status, first.exit_code, first.base_commit, first.revision_number) == (
        "finished",
        0,
        SEED_COMMIT,
        None,
    )
    assert first.summary["counts"] == {"passed": 4, "failed": 0, "error": 0, "skipped": 0}
    assert first.stage_run_id == rig.stage_run_id and first.results is not None
    item = await rig.harness.item(rig.item_id)
    assert item.build_plan is not None and item.build_plan["image_key"] == "python-3.12"
    # work, base, then the added test on the unchanged code (a probe: it is not stored as a run)
    assert await rig.requests() == [("work", "python-3.12"), ("base", "python-3.12"), ("work", "python-3.12")]
    request = rig.sandbox.run_requests[0][1]
    assert request.env == {"PYTHONPATH": "/deps/site:/src"}
    assert request.install is not None and "--target /deps/site" in request.install


async def test_a_new_failure_names_the_test_and_the_base_run_is_cached(rig: Rig) -> None:
    broken = {**THREE, "calc::b": "failed"}
    outcome = await rig.run(finished(THREE), finished(THREE))
    assert isinstance(outcome, Passed)

    outcome = await rig.run(finished(broken))

    assert isinstance(outcome, TestsFailed)
    assert outcome.new_failures == ["calc::b"]
    # the second stage run started only the work side
    assert await rig.requests() == [
        ("work", "python-3.12"),
        ("base", "python-3.12"),
        ("work", "python-3.12"),  # the added test on the unchanged code
        ("work", "python-3.12"),
    ]
    assert [row.side for row in await rig.rows()] == ["work", "base", "work"]


async def test_the_cache_is_not_used_for_another_plan_or_another_commit(
    rig: Rig, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    await rig.run(finished(THREE), finished(THREE))
    async with session_factory() as session, session.begin():
        await session.execute(sa.update(Repository).values(build_override=OVERRIDE))

    changed = await rig.run(finished(exit_code=0), finished(exit_code=0))
    assert isinstance(changed, Passed)
    assert len(rig.sandbox.run_requests) == 6

    async with session_factory() as session, session.begin():
        await session.execute(sa.update(TestRun).values(base_commit="old"))
    await rig.run(finished(exit_code=0), finished(exit_code=0))
    assert len(rig.sandbox.run_requests) == 9


async def test_a_skipped_test_is_weakened(rig: Rig) -> None:
    outcome = await rig.run(finished({**THREE, "calc::b": "skipped"}), finished(THREE))

    assert isinstance(outcome, TestsFailed)
    assert outcome.new_failures == ["calc::b"]
    assert outcome.summary.startswith("tests_weakened:")


async def test_a_clean_exit_with_fewer_results_than_base_fails(rig: Rig) -> None:
    outcome = await rig.run(finished({"calc::a": "passed"}, exit_code=0), finished(THREE))

    assert isinstance(outcome, TestsFailed)
    assert outcome.new_failures == ["calc::b", "calc::c"]


async def test_added_tests_that_fail_on_base_and_pass_on_the_change_pass(rig: Rig) -> None:
    outcome = await rig.run(finished(THREE), finished(THREE), on_base=RED)

    assert isinstance(outcome, Passed)
    # the change is back in the work tree afterwards, and the probe run left no row of its own
    assert await rig.changed() == [ADDED_TEST]
    assert [row.side for row in await rig.rows()] == ["work", "base"]


async def test_an_added_test_that_fails_on_the_change_is_a_failure(rig: Rig) -> None:
    work = {**THREE, ADDED_ID: "failed"}
    outcome = await rig.run(finished(work), finished(THREE))

    assert isinstance(outcome, TestsFailed)
    assert outcome.new_failures == [ADDED_ID, ADDED_TEST]


async def test_added_tests_that_pass_on_the_unchanged_code_are_tests_failed(rig: Rig) -> None:
    outcome = await rig.run(finished(THREE), finished(THREE), on_base=GREEN_ON_BASE)

    assert isinstance(outcome, TestsFailed)
    assert outcome.summary.startswith("the tests this change added do not fail on the unchanged code")
    assert outcome.new_failures == [ADDED_TEST]
    assert await rig.changed() == [ADDED_TEST]


async def test_an_added_test_that_no_run_reports_on_base_does_not_count_as_failing(rig: Rig) -> None:
    outcome = await rig.run(finished(THREE), finished(THREE), on_base=finished(THREE))

    assert isinstance(outcome, TestsFailed)
    assert outcome.new_failures == [ADDED_TEST]


async def test_a_change_without_a_new_test_is_tests_failed_and_runs_nothing(rig: Rig) -> None:
    outcome = await rig.run(finished(THREE), finished(THREE), added=False)

    assert outcome == TestsFailed(new_failures=[], summary="the change adds no unit test for the fix")
    assert rig.sandbox.run_requests == []


async def test_a_new_non_test_file_is_not_an_added_test(rig: Rig) -> None:
    helper = rig.sandbox.workspace_dir(rig.item_id) / "work" / "tests" / "helper.py"
    helper.parent.mkdir(parents=True, exist_ok=True)
    helper.write_text("X = 1\n")

    outcome = await rig.run(finished(THREE), finished(THREE), added=False)

    assert isinstance(outcome, TestsFailed) and "adds no unit test" in outcome.summary


async def test_a_failure_that_base_has_too_is_not_new(rig: Rig) -> None:
    red = {**THREE, "calc::c": "failed"}
    outcome = await rig.run(finished(red), finished(red))
    assert isinstance(outcome, Passed) and "fail on the original code too" in outcome.summary


async def test_a_failed_install_on_work_only_is_tests_failed(rig: Rig) -> None:
    outcome = await rig.run(INSTALL_FAILED, finished(THREE))
    assert isinstance(outcome, TestsFailed) and outcome.new_failures == ["(install)"]
    stored = (await rig.rows())[0]
    assert (stored.install_exit_code, stored.exit_code, stored.output_tail) == (1, None, "no network")
    assert stored.summary["install_failed"] is True


async def test_the_same_failed_install_on_base_is_a_question(rig: Rig) -> None:
    outcome = await rig.run(INSTALL_FAILED, INSTALL_FAILED)
    assert isinstance(outcome, CannotRun) and "original code" in outcome.question


async def test_a_timed_out_work_run_is_tests_failed(rig: Rig) -> None:
    timed_out = RunStatus(status="finished", phase="done", timed_out=True, result_files=[])
    outcome = await rig.run(timed_out, finished(THREE))
    assert isinstance(outcome, TestsFailed) and outcome.new_failures == ["(timeout)"]


async def test_a_collection_error_on_work_only_is_tests_failed(rig: Rig) -> None:
    broken = "<testsuite name='p'><testcase classname='c' name='c'><error message='collection failure'/></testcase></testsuite>"
    status = RunStatus(
        status="finished", phase="done", exit_code=2, result_files=[ResultFile(path="j.xml", content=broken)]
    )
    outcome = await rig.run(status, finished(THREE))
    assert isinstance(outcome, TestsFailed) and outcome.new_failures == ["(collection)"]


async def test_an_unknown_layout_asks_for_the_build(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings, sandbox: Sandbox
) -> None:
    rig = await _rig((session_factory, _settings(settings), ScriptedStages()), sandbox, {"README.md": "hi\n"})
    outcome = await rig.run()
    assert isinstance(outcome, CannotRun) and "No build files" in outcome.question
    assert rig.sandbox.run_requests == []


async def test_an_override_wins_and_exit_code_runs_are_compared_by_status(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings, sandbox: Sandbox
) -> None:
    rig = await _rig((session_factory, _settings(settings), ScriptedStages()), sandbox, override=OVERRIDE)
    red = RunStatus(status="finished", phase="done", exit_code=1)
    green = RunStatus(status="finished", phase="done", exit_code=0)

    both = await rig.run(red, red)
    assert isinstance(both, CannotRun) and "exit status" in both.question
    # the red base is cached, so a green work run now passes
    assert isinstance(await rig.run(green), Passed)
    async with session_factory() as session, session.begin():
        await session.execute(sa.update(TestRun).values(base_commit="old"))
    broke = await rig.run(red, green)
    assert isinstance(broke, TestsFailed) and broke.new_failures == ["(suite)"]
    item = await rig.harness.item(rig.item_id)
    assert item.build_plan is not None and item.build_plan["source"] == "override"


async def test_an_invalid_stored_override_is_a_question(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings, sandbox: Sandbox
) -> None:
    rig = await _rig(
        (session_factory, _settings(settings), ScriptedStages()), sandbox, override={"image": "python-3.12"}
    )
    outcome = await rig.run()
    assert isinstance(outcome, CannotRun) and "not valid" in outcome.question


async def test_an_image_sandboxd_does_not_know_is_a_question(rig: Rig) -> None:
    rig.sandbox.refuse = SandboxError("unknown_image", "No such image", 422)
    outcome = await rig.run()
    assert isinstance(outcome, CannotRun) and "python-3.12" in outcome.question


async def test_other_sandbox_refusals_are_errors(rig: Rig) -> None:
    rig.sandbox.refuse = SandboxError("workspace_not_found", "gone", 404)
    with pytest.raises(SandboxError):
        await rig.run()


async def test_a_run_sandboxd_could_not_carry_out_is_an_error_and_is_stored(rig: Rig) -> None:
    broken = RunStatus(status="finished", phase="snapshot", error="the run could not be carried out")
    with pytest.raises(SandboxRunError):
        await rig.run(broken)
    assert [(row.side, row.status) for row in await rig.rows()] == [("work", "error")]
    # an errored run is never taken as a baseline
    await rig.run(finished(THREE), finished(THREE))
    assert [row.side for row in await rig.rows()] == ["work", "work", "base"]


async def test_a_run_that_outlives_the_stage_deadline_raises(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings, sandbox: Sandbox
) -> None:
    rig = await _rig(
        (session_factory, _settings(settings, stage_timeout_seconds=1), ScriptedStages()), sandbox, poll=0.05
    )
    with pytest.raises(TimeoutError):
        await rig.run(on_base=RunStatus(status="running", phase="test"))


@dataclass
class WithTester(ScriptedStages):
    """Scripted stages, except that the tester is the real one."""

    tester: TesterStage | None = None

    async def answer(self, ctx: StageContext) -> StageOutcome:
        if ctx.stage == Stage.TESTER and self.tester is not None:
            self.contexts.append(ctx)
            return await self.tester.run(ctx)
        return await super().answer(ctx)


async def test_through_the_orchestrator_a_late_run_becomes_an_error_outcome(
    seeded: str, session_factory: async_sessionmaker[AsyncSession], settings: Settings, sandbox: Sandbox
) -> None:
    stages = WithTester()
    rig = await _rig(
        (session_factory, _settings(settings, stage_timeout_seconds=1), stages), sandbox, poll=0.05
    )
    stages.tester = rig.tester
    rig.add_test()
    sandbox.next_run_status = RunStatus(status="running", phase="test")

    await rig.harness.drain()

    async with session_factory() as session:
        results = list(
            await session.scalars(
                sa.select(StageRun.result).where(
                    StageRun.stage == "tester", StageRun.work_item_id == rig.item_id
                )
            )
        )
    assert any(result is not None and result["kind"] == "error" for result in results)
    async with session_factory() as session:
        assert await session.scalar(sa.select(sa.func.count()).select_from(WorkItem)) == 1


PREVIEW: dict[str, JsonValue] = {
    "image": "browser",
    "install": "npm ci",
    "start": "npm run preview -- --port 4173",
    "url": "http://127.0.0.1:4173",
    "paths": ["/", "/orders"],
}
PNG = b"\x89PNG\r\n\x1a\n" + b"fake"


def preview_run(*, ready: bool = True) -> RunStatus:
    """What the browser run leaves: a manifest, and a PNG for the first page only (the second failed)."""
    pages = [
        {"path": "/", "file": "00.png", "status": 200, "title": "Shop"},
        {"path": "/orders", "file": None, "error": "Timeout 30000ms exceeded"},
    ]
    manifest = {"ready": ready, "error": None if ready else "no answer", "pages": pages if ready else []}
    files = [ResultFile(path=".sdlc-results/screens/manifest.json", content=json.dumps(manifest))]
    if ready:
        files.append(
            ResultFile(
                path=".sdlc-results/screens/00.png", content=base64.b64encode(PNG).decode(), encoding="base64"
            )
        )
    return RunStatus(status="finished", phase="done", exit_code=0, result_files=files)


async def _screenshots(rig: Rig) -> list[Screenshot]:
    async with rig.harness.factory() as session:
        found = await session.scalars(sa.select(Screenshot).order_by(Screenshot.side, Screenshot.ordinal))
        return list(found.all())


async def test_a_passing_change_screenshots_base_and_work_with_the_preview_profile(
    rig: Rig, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as session, session.begin():
        await session.execute(sa.update(Repository).values(preview=PREVIEW))

    # work, base, the added test on the unchanged code, then the two preview runs
    outcome = await rig.run(finished(THREE), finished(THREE), RED, preview_run(), preview_run())

    assert isinstance(outcome, Passed)
    assert (await rig.requests())[-2:] == [("base", "browser"), ("work", "browser")]
    request = rig.sandbox.run_requests[-1][1]
    assert request.install == "npm ci" and "sdlc-screenshot --base-url http://127.0.0.1:4173" in request.test
    rows = await _screenshots(rig)
    assert [(r.side, r.ordinal, r.page_path) for r in rows] == [
        ("base", 0, "/"),
        ("base", 1, "/orders"),
        ("work", 0, "/"),
        ("work", 1, "/orders"),
    ]
    shot, failed = rows[2], rows[3]
    assert (shot.png, shot.page_status, shot.title, shot.error) == (PNG, 200, "Shop", None)
    assert shot.stage_run_id == rig.stage_run_id and shot.sha256 is not None
    assert (failed.png, failed.sha256, failed.error) == (None, None, "Timeout 30000ms exceeded")


async def test_an_app_that_does_not_start_is_recorded_and_the_verdict_stands(
    rig: Rig, session_factory: async_sessionmaker[AsyncSession]
) -> None:
    async with session_factory() as session, session.begin():
        await session.execute(sa.update(Repository).values(preview=PREVIEW))

    outcome = await rig.run(
        finished(THREE), finished(THREE), RED, preview_run(ready=False), preview_run(ready=False)
    )

    assert isinstance(outcome, Passed)
    rows = await _screenshots(rig)
    assert len(rows) == 4
    assert all(r.png is None and r.error == "the app did not start: no answer" for r in rows)


async def test_no_preview_profile_or_a_failing_change_takes_no_screenshots(rig: Rig) -> None:
    passed = await rig.run(finished(THREE), finished(THREE))
    failed = await rig.run(finished({**THREE, "calc::b": "failed"}))

    assert isinstance(passed, Passed) and isinstance(failed, TestsFailed)
    assert all(image != "browser" for _, image in await rig.requests())
    assert await _screenshots(rig) == []
