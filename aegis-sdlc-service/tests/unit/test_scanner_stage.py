"""The scanner stage: only findings that are new against base block; a clean work tree skips base."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from aegis_sdlc.agents.security_scan.stage import ScannerStage
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.pipeline.outcomes import Blockers, Clean, StageOutcome
from aegis_sdlc.sandbox.models import ResultFile, RunStatus
from tests.fakes.sandbox import FakeSandboxClient
from tests.planqa_helpers import Rig, make_rig

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("verified_step_log")]


@pytest.fixture
def sandbox() -> Iterator[FakeSandboxClient]:
    fake = FakeSandboxClient()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
async def rig(
    seeded: str,
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    sandbox: FakeSandboxClient,
) -> Rig:
    return await make_rig(session_factory, settings, sandbox)


def raw(fp: str, severity: str, rule: str = "r1") -> str:
    return (
        f'{{"scanner":"sast","rule":"{rule}","severity":"{severity}","path":"a.py","line":3,'
        f'"message":"m {fp}","fp":"{fp}"}}'
    )


def report(*findings: str) -> RunStatus:
    body = f'{{"version":1,"files":2,"truncated":false,"findings":[{",".join(findings)}]}}'
    return RunStatus(
        status="finished",
        phase="done",
        exit_code=0,
        result_files=[ResultFile(path=".sdlc-results/scan.json", content=body)],
    )


async def run(rig: Rig, *statuses: RunStatus) -> StageOutcome:
    rig.sandbox.run_queue.extend(statuses)
    stage = ScannerStage(rig.sandbox, rig.factory, rig.settings, poll_interval_s=0.0)
    return await stage.run(rig.ctx(Stage.SCANNER))


async def test_new_blocker_blocks_and_both_sides_scanned(rig: Rig) -> None:
    outcome = await run(rig, report(raw("a", "blocker")), report())
    assert isinstance(outcome, Blockers)
    assert [f.severity for f in outcome.findings] == ["blocker"]
    assert [r.side for _, r in rig.sandbox.run_requests] == ["work", "base"]


async def test_finding_also_on_base_does_not_block(rig: Rig) -> None:
    outcome = await run(rig, report(raw("a", "blocker")), report(raw("a", "blocker")))
    assert isinstance(outcome, Clean)
    assert outcome.findings[0].severity == "minor"
    assert outcome.findings[0].message.startswith("pre-existing: ")


async def test_only_the_new_one_blocks_when_mixed(rig: Rig) -> None:
    outcome = await run(rig, report(raw("old", "major"), raw("new", "major")), report(raw("old", "major")))
    assert isinstance(outcome, Blockers)
    blocking = [f for f in outcome.findings if f.severity == "major"]
    assert len(blocking) == 1 and "new" in blocking[0].message


async def test_clean_work_tree_skips_base(rig: Rig) -> None:
    outcome = await run(rig, report())
    assert isinstance(outcome, Clean) and outcome.findings == []
    assert [r.side for _, r in rig.sandbox.run_requests] == ["work"]


async def test_new_minor_is_advisory(rig: Rig) -> None:
    outcome = await run(rig, report(raw("m", "minor")), report())
    assert isinstance(outcome, Clean)
    assert outcome.findings[0].severity == "minor"
