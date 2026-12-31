"""The tester stage against real sandboxd, real run images and the real package registries.

One test per sample repo: detect, run the work tree (green), plant a bug through `propose`, run again
(`tests_failed` naming the broken test, with the base run reused). `python-tiny` has a GitHub Actions
workflow, so it goes through the workflow path; the others through file detection. A second
`python-tiny` test plants a change that makes the tests skip and so exercises the behavioural check.

Run with `docker compose -f services/sdlc/docker-compose.sandbox-test.yml run --rm sandbox-test`
(`pytest -m docker -k python tests/sandbox/live` as the command runs one repo). The first Maven and Node
runs download their dependencies and are slow.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.dev_qa.stage import TesterStage
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, StageRunStatus
from aegis_sdlc.models.tables import Repository, StageRun, TestRun
from aegis_sdlc.pipeline.base import StageContext, WorkItemSnapshot
from aegis_sdlc.pipeline.outcomes import Passed, StageOutcome, TestsFailed
from aegis_sdlc.sandbox import specs
from aegis_sdlc.sandbox.client import HttpSandboxClient
from aegis_sdlc.sandbox.docker_ops import DockerRuntime
from aegis_sdlc.workspace.lifecycle import ensure_workspace
from aegis_sdlc.workspace.models import CreateEdit, Edit, ReplaceEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.harness import Harness
from tests.fakes.stages import ScriptedStages
from tests.unit.test_fixtures import apply_patch, load

pytestmark = pytest.mark.docker

SKIP_ON_IMPORT = "import pytest\n\npytest.skip('not today', allow_module_level=True)\n"


# The tester wants a change that adds a test which fails on the unchanged code. Each sample repo gets a small
# feature (`mul`) and a new test file for it: on base the test cannot be built, on the work tree it passes.
FEATURES: dict[str, tuple[str, str, str, str]] = {
    # fixture: (source file, text appended to it, new test file, its content)
    "python-tiny": (
        "tiny.py",
        "\n\ndef mul(a: int, b: int) -> int:\n    return a * b\n",
        "test_mul.py",
        "from tiny import mul\n\n\ndef test_mul() -> None:\n    assert mul(2, 3) == 6\n",
    ),
    "node-tiny": (
        "tiny.js",
        "\nfunction mul(a, b) {\n  return a * b;\n}\n\nmodule.exports.mul = mul;\n",
        "mul.test.js",
        "'use strict';\n\nconst { mul } = require('./tiny');\n\ntest('mul', () => {\n  expect(mul(2, 3)).toBe(6);\n});\n",
    ),
    "maven-tiny": (
        "src/main/java/dev/aegis/Tiny.java",
        "",
        "src/test/java/dev/aegis/MulTest.java",
        "package dev.aegis;\n\nimport static org.junit.jupiter.api.Assertions.assertEquals;\n\n"
        "import org.junit.jupiter.api.Test;\n\nclass MulTest {\n    @Test\n    void mul() {\n"
        "        assertEquals(6, Tiny.mul(2, 3));\n    }\n}\n",
    ),
    "go-tiny": (
        "tiny.go",
        "\n// Mul returns a * b.\nfunc Mul(a, b int) int {\n\treturn a * b\n}\n",
        "mul_test.go",
        'package tiny\n\nimport "testing"\n\nfunc TestMul(t *testing.T) {\n'
        '\tif got := Mul(2, 3); got != 6 {\n\t\tt.Fatalf("Mul(2, 3) = %d, want 6", got)\n\t}\n}\n',
    ),
}
MAVEN_MUL = "\n    public static int mul(int a, int b) {\n        return a * b;\n    }\n}\n"


def _with_feature(fixture: str, text: str) -> str:
    """`text` (the source file, possibly with a bug planted) plus the feature."""
    if fixture == "maven-tiny":
        return text.rstrip().removesuffix("}").rstrip() + "\n" + MAVEN_MUL
    return text + FEATURES[fixture][1]


@dataclass
class Rig:
    factory: async_sessionmaker[AsyncSession]
    sandbox: HttpSandboxClient
    tools: WorkspaceTools
    tester: TesterStage
    item_id: uuid.UUID
    stage_run_id: uuid.UUID
    fixture: str

    async def run(self) -> StageOutcome:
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
        ctx = StageContext(
            stage=Stage.TESTER, stage_run_id=self.stage_run_id, attempt=1, round=1, work_item=item
        )
        return await self.tester.run(ctx)

    async def runs(self) -> list[tuple[str, str]]:
        async with self.factory() as session:
            rows = await session.scalars(sa.select(TestRun).order_by(TestRun.started_at))
            return [(row.side, row.status) for row in rows]

    def feature(self) -> list[Edit]:
        """A new function and a new test file for it."""
        source, _, test_path, test_text = FEATURES[self.fixture]
        original = load(self.fixture)[source]
        return [
            ReplaceEdit(path=source, old=original, new=_with_feature(self.fixture, original)),
            CreateEdit(path=test_path, content=test_text),
        ]

    async def add_feature(self) -> None:
        """Propose the feature and its test (the tester wants a test the change adds)."""
        # the workspace is created on first use; the tester would do it, but the change comes first here
        await ensure_workspace(self.factory, self.sandbox, work_item_id=self.item_id, allow_fixtures=True)
        result = await self.tools.propose(self.feature(), "add mul with a test")
        assert result.ok, result.findings

    async def plant(self) -> None:
        """The same change with a bug planted in `sub`; a proposal replaces the previous one."""
        files = load(self.fixture)
        patched = apply_patch(files, files[".plant.patch"])
        source, _, _, _ = FEATURES[self.fixture]
        assert patched[source] != files[source]
        edits: list[Edit] = [
            ReplaceEdit(path=source, old=files[source], new=_with_feature(self.fixture, patched[source])),
            self.feature()[1],
        ]
        result = await self.tools.propose(edits, "plant a bug")
        assert result.ok, result.findings


@pytest.fixture
async def rig(
    request: pytest.FixtureRequest,
    seeded: str,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    sandbox: HttpSandboxClient,
    docker_runtime: DockerRuntime,
) -> AsyncIterator[Rig]:
    fixture: str = request.param
    live_settings = settings.model_copy(
        update={
            "sandbox_allow_fixtures": True,
            "open_prs_per_repo_limit": 20,
            "test_run_timeout_seconds": 900,
        }
    )
    harness = Harness(session_factory, live_settings, ScriptedStages())
    item_id = await harness.accept()
    async with session_factory() as session, session.begin():
        await session.execute(sa.update(Repository).values(source=f"fixture:{fixture}"))
        stage_run = await _stage_run(session, item_id)
    tools = WorkspaceTools(sandbox, item_id, RepoPolicy())
    tester = TesterStage(
        sandbox,
        session_factory,
        lambda work_item_id: WorkspaceTools(sandbox, work_item_id, RepoPolicy()),
        live_settings,
        poll_interval_s=1.0,
    )
    try:
        yield Rig(session_factory, sandbox, tools, tester, item_id, stage_run, fixture)
    finally:
        await sandbox.delete_workspace(item_id)
        selector = specs.workspace_selector(item_id)
        assert docker_runtime.list_containers(selector) == []
        assert docker_runtime.list_volumes(selector) == []


async def _stage_run(session: AsyncSession, item_id: uuid.UUID) -> uuid.UUID:
    run = StageRun(
        work_item_id=item_id,
        stage="tester",
        round=1,
        status=StageRunStatus.RUNNING.value,
        dispatched_at=datetime.now(UTC),
    )
    session.add(run)
    await session.flush()
    return run.id


async def _detected(rig: Rig) -> dict[str, object]:
    async with rig.factory() as session:
        plan = await session.scalar(
            sa.text("SELECT build_plan FROM work_items WHERE id = :id"), {"id": rig.item_id}
        )
    assert isinstance(plan, dict)
    return plan


def _assert_planted(outcome: StageOutcome, broken: str) -> None:
    assert isinstance(outcome, TestsFailed), outcome
    assert any(broken in failure for failure in outcome.new_failures), outcome


@pytest.mark.parametrize("rig", ["python-tiny"], indirect=True)
async def test_python_tiny_through_the_workflow(rig: Rig) -> None:
    await rig.add_feature()
    first = await rig.run()
    assert isinstance(first, Passed), first
    plan = await _detected(rig)
    assert (plan["source"], plan["stack"], plan["image_key"]) == ("workflow", "python", "python-3.12")

    await rig.plant()
    _assert_planted(await rig.run(), "sub")
    # work, base, then work again: the base run was reused
    assert await rig.runs() == [("work", "finished"), ("base", "finished"), ("work", "finished")]


@pytest.mark.parametrize("rig", ["python-tiny"], indirect=True)
async def test_python_tiny_tests_made_to_skip_are_weakened(rig: Rig) -> None:
    await rig.add_feature()
    assert isinstance(await rig.run(), Passed)
    # a change in the source (the Coder cannot touch existing tests) that skips every test importing it
    original = load("python-tiny")["tiny.py"]
    result = await rig.tools.propose(
        [
            ReplaceEdit(
                path="tiny.py", old=original, new=SKIP_ON_IMPORT + _with_feature("python-tiny", original)
            ),
            rig.feature()[1],
        ]
    )
    assert result.ok, result.findings

    outcome = await rig.run()

    assert isinstance(outcome, TestsFailed), outcome
    assert outcome.summary.startswith("tests_weakened:"), outcome.summary
    assert any(failure.startswith("test_tiny::") for failure in outcome.new_failures), outcome


@pytest.mark.parametrize("rig", ["node-tiny"], indirect=True)
async def test_node_tiny_from_files(rig: Rig) -> None:
    await rig.add_feature()
    first = await rig.run()
    assert isinstance(first, Passed), first
    plan = await _detected(rig)
    assert (plan["source"], plan["stack"], plan["result_format"]) == ("files", "node", "junit")

    await rig.plant()
    _assert_planted(await rig.run(), "sub")
    assert await rig.runs() == [("work", "finished"), ("base", "finished"), ("work", "finished")]


@pytest.mark.parametrize("rig", ["maven-tiny"], indirect=True)
async def test_maven_tiny_from_files(rig: Rig) -> None:
    await rig.add_feature()
    first = await rig.run()
    assert isinstance(first, Passed), first
    plan = await _detected(rig)
    assert (plan["source"], plan["stack"], plan["image_key"]) == ("files", "maven", "maven-3.9-jdk-17")

    await rig.plant()
    _assert_planted(await rig.run(), "sub")
    assert await rig.runs() == [("work", "finished"), ("base", "finished"), ("work", "finished")]


@pytest.mark.parametrize("rig", ["go-tiny"], indirect=True)
async def test_go_tiny_from_files(rig: Rig) -> None:
    await rig.add_feature()
    first = await rig.run()
    assert isinstance(first, Passed), first
    plan = await _detected(rig)
    assert (plan["source"], plan["stack"], plan["result_format"]) == ("files", "go", "go-json")

    await rig.plant()
    _assert_planted(await rig.run(), "Sub")
    assert await rig.runs() == [("work", "finished"), ("base", "finished"), ("work", "finished")]
