"""Post QA: scripted model turns, read-only app tool, and the cases where a person must verify."""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

from aegis_sdlc.agents.post_qa import stage as post_qa
from aegis_sdlc.agents.post_qa.stage import NEEDS_A_PERSON, PostQaFinish, PostQaStage
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage
from aegis_sdlc.integrations.app_http import AppProfile
from aegis_sdlc.pipeline import stage_audit as audit_module
from aegis_sdlc.pipeline.base import PreviousOutcome, StageContext, WorkItemSnapshot
from aegis_sdlc.pipeline.outcomes import (
    AcceptanceCriterion,
    Deployed,
    NeedsInfo,
    NotVerified,
    PlanReady,
    Reproduced,
    StageOutcome,
    Verified,
)
from tests.planqa_helpers import LoopCall, ScriptedLoop

APP_URL = "https://app.example.test"


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@db/aegis_sdlc",
        redis_url="redis://redis:6379/0",
        signing_key_file=tmp_path / "k.pem",
        app_env="test",
        aegis_base_url="http://aegis.test",
    )


def _reproduced(*criteria: AcceptanceCriterion) -> Reproduced:
    return Reproduced(
        cause="code",
        evidence="500",
        steps=["GET /cart/1/total"],
        error_signature="WrongTotal:shop.total",
        acceptance_criteria=list(
            criteria or (AcceptanceCriterion(text="GET /cart/1/total returns 100", read_only_checkable=True),)
        ),
    )


def _ctx(reproduced: Reproduced | None) -> StageContext:
    item = WorkItemSnapshot(
        id=uuid.uuid4(),
        client_id="aegis",
        incident_id="INC-1",
        diagnosis_id="DIAG-1",
        plan_id="PLAN-1",
        repo_full_name="acme/shop",
        base_branch="main",
        acceptance_check="total includes the last item",
        reproducible=True,
        branch_name="fix",
        pr_number=7,
        pr_url="https://github.test/acme/shop/pull/7",
    )
    previous: list[StageOutcome] = [PlanReady(plan="sum all items", reproducible=True)]
    if reproduced is not None:
        previous.append(reproduced)
    previous.append(Deployed(head_sha="abc1234", evidence="CI green"))
    return StageContext(
        stage=Stage.POST_QA,
        stage_run_id=uuid.uuid4(),
        attempt=1,
        round=1,
        work_item=item,
        previous_outcomes=tuple(PreviousOutcome(Stage.PRE_QA, 1, o) for o in previous),
    )


@pytest.fixture(autouse=True)
def no_database(monkeypatch: pytest.MonkeyPatch) -> None:
    async def record(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(audit_module, "record", record)
    monkeypatch.setattr(post_qa, "log_prompt", record)


class _Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.settings = _settings(tmp_path)
        self.app_requests: list[httpx.Request] = []
        self.app_handler: Any = None

    def app_http(self) -> httpx.AsyncClient:
        def handle(request: httpx.Request) -> httpx.Response:
            self.app_requests.append(request)
            if self.app_handler is not None:
                answer: httpx.Response = self.app_handler(request)
                return answer
            return httpx.Response(200, headers={"content-type": "text/plain"}, text="100")

        return httpx.AsyncClient(transport=httpx.MockTransport(handle))

    async def run(
        self, *scripts: Any, profile: AppProfile | None, reproduced: Reproduced | None
    ) -> tuple[StageOutcome, ScriptedLoop]:
        async def profile_source(ctx: StageContext) -> AppProfile | None:
            return profile

        loop = ScriptedLoop(*scripts)
        stage = PostQaStage(loop, None, self.settings, profile_source, self.app_http)  # type: ignore[arg-type]
        return await stage.run(_ctx(reproduced)), loop


@pytest.fixture
def rig(tmp_path: Path) -> _Rig:
    return _Rig(tmp_path)


def _profile(*, write_allowed: bool = False) -> AppProfile:
    return AppProfile(url=APP_URL, version_url=None, write_allowed=write_allowed, auth_env=None)


async def _never(call: LoopCall) -> None:
    raise AssertionError("the model must not run")


async def test_verified_when_the_checks_pass(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        got = await call.use("app_request", method="GET", path="/cart/1/total")
        assert got.text.startswith("status: 200")
        finish = PostQaFinish(outcome="verified", evidence="GET /cart/1/total returned 100")
        assert await call.finish(finish) is None

    outcome, loop = await rig.run(script, profile=_profile(), reproduced=_reproduced())

    assert outcome == Verified(evidence="GET /cart/1/total returned 100")
    assert loop.calls[0].stage is Stage.POST_QA
    assert set(loop.calls[0].tools) == {"app_request"}
    context = "".join(b.text for b in loop.calls[0].prompts.context)
    for expected in (
        "GET /cart/1/total returns 100",
        "WrongTotal:shop.total",
        "abc1234",
        "sum all items",
        "pull/7",
    ):
        assert expected in context


async def test_not_verified_keeps_what_failed(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        await call.use("app_request", method="GET", path="/cart/1/total")
        assert await call.finish(PostQaFinish(outcome="not_verified", details="still returns 90")) is None

    outcome, _ = await rig.run(script, profile=_profile(), reproduced=_reproduced())

    assert outcome == NotVerified(details="still returns 90")


async def test_no_read_only_criterion_needs_a_person(rig: _Rig) -> None:
    outcome, loop = await rig.run(
        _never,
        profile=_profile(),
        reproduced=_reproduced(AcceptanceCriterion(text="the e-mail shows 100", read_only_checkable=False)),
    )

    assert outcome == NeedsInfo(question=NEEDS_A_PERSON)
    assert loop.calls == []
    assert rig.app_requests == []


async def test_no_app_profile_needs_a_person(rig: _Rig) -> None:
    outcome, loop = await rig.run(_never, profile=None, reproduced=_reproduced())

    assert outcome == NeedsInfo(question=NEEDS_A_PERSON)
    assert loop.calls == []


async def test_no_pre_qa_record_needs_a_person(rig: _Rig) -> None:
    outcome, _ = await rig.run(_never, profile=_profile(), reproduced=None)

    assert outcome == NeedsInfo(question=NEEDS_A_PERSON)


async def test_the_tool_is_get_only_even_when_the_app_allows_writes(rig: _Rig) -> None:
    async def script(call: LoopCall) -> None:
        refused = await call.use("app_request", method="POST", path="/cart/1/clear", body="{}")
        assert "GET and HEAD" in refused.text
        got = await call.use("app_request", method="GET", path="/cart/1/total")
        assert got.text.startswith("status: 200")
        assert await call.finish(PostQaFinish(outcome="verified", evidence="GET returned 100")) is None

    outcome, _ = await rig.run(script, profile=_profile(write_allowed=True), reproduced=_reproduced())

    assert isinstance(outcome, Verified)
    assert [(r.method, r.url.path) for r in rig.app_requests] == [
        ("GET", "/"),
        ("GET", "/cart/1/total"),
    ]  # the up check, then the model


def test_a_verdict_needs_its_field() -> None:
    with pytest.raises(ValueError, match="needs evidence"):
        PostQaFinish(outcome="verified")
    with pytest.raises(ValueError, match="needs details"):
        PostQaFinish(outcome="not_verified")


async def test_a_deployed_app_that_is_down_is_not_verified_and_the_model_does_not_run(rig: _Rig) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    rig.app_handler = down

    outcome, loop = await rig.run(_never, profile=_profile(), reproduced=_reproduced())

    assert isinstance(outcome, NotVerified)
    assert "not answering" in outcome.details and "/healthz" in outcome.details
    assert loop.calls == []
