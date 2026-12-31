"""Planner: Pre QA's reproduction, the retry history, the knowledge-base tool, the file vetting and the finish schema.

A scripted loop stands in for the model and the step log is captured (no database), like the Pre QA unit tests.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from pydantic import ValidationError

from aegis_sdlc.agents.planner import stage as planner
from aegis_sdlc.agents.planner.stage import PlannerStage, RetryHistory, RetryHistorySource
from aegis_sdlc.ai.plan_qa_schemas import PlannerFinish, planner_schema
from aegis_sdlc.core.config import Settings
from aegis_sdlc.core.domain import Stage, StepKind
from aegis_sdlc.core.json_types import JsonValue
from aegis_sdlc.integrations.aegis.knowledge_base import UNAVAILABLE, KnowledgeBaseClient
from aegis_sdlc.pipeline import stage_audit as audit_module
from aegis_sdlc.pipeline.base import PreviousOutcome, StageContext, WorkItemSnapshot
from aegis_sdlc.pipeline.outcomes import AcceptanceCriterion, PlanReady, Reproduced, StageOutcome
from aegis_sdlc.prompts import Prompt, load_prompt
from aegis_sdlc.security.keys import LocalKeySigner
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient
from tests.planqa_helpers import TREE, LoopCall, ScriptedLoop

SIGNER = LocalKeySigner(Ed25519PrivateKey.generate(), "k1")
SECRET = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
PLAN_DATA: dict[str, Any] = {
    "outcome": "plan_ready",
    "classification": "defect",
    "root_cause": "the slice drops the last item",
    "acceptance_criteria": ["total includes the last item"],
    "steps": [{"file": "shop/total.py", "what": "sum all items"}],
    "affected_files": [{"path": "shop/total.py", "why": "the bug"}],
    "test_hint": "call compute_total with two items",
}
PRE_QA = Reproduced(
    cause="code",
    summary="checkout drops the last item",
    steps=["GET /cart/1/total", "compare with the item prices"],
    evidence="GET /cart/1/total returned 90, the items add up to 100",
    error_signature="WrongTotal:shop.total.compute_total",
    acceptance_criteria=[
        AcceptanceCriterion(text="GET /cart/1/total returns 100", read_only_checkable=True),
        AcceptanceCriterion(text="the order e-mail shows 100", read_only_checkable=False),
    ],
)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://u:p@db/aegis_sdlc",
        redis_url="redis://redis:6379/0",
        signing_key_file=tmp_path / "k.pem",
        app_env="test",
        aegis_base_url="http://aegis.test",
    )


def _ctx(at_round: int, previous: tuple[PreviousOutcome, ...]) -> StageContext:
    item = WorkItemSnapshot(
        id=uuid.uuid4(),
        client_id="aegis",
        incident_id="INC-1",
        diagnosis_id="DIAG-1",
        plan_id="PLAN-1",
        repo_full_name="acme/shop",
        base_branch="main",
        acceptance_check="total includes the last item",
        reproducible=None,
        branch_name=None,
        pr_number=None,
        pr_url=None,
    )
    return StageContext(
        stage=Stage.PLANNER,
        stage_run_id=uuid.uuid4(),
        attempt=1,
        round=at_round,
        work_item=item,
        previous_outcomes=previous,
    )


def _plan(**update: object) -> PlannerFinish:
    return PlannerFinish.model_validate({**PLAN_DATA, **update})


def _given(history: RetryHistory) -> RetryHistorySource:
    async def source(ctx: StageContext) -> RetryHistory:
        return history

    return source


async def _no_history(ctx: StageContext) -> RetryHistory:
    return RetryHistory()


async def _finish(call: LoopCall, finish: PlannerFinish) -> None:
    assert await call.finish(finish) is None


class Ledger:
    """What the stage would have written to the step log, and the prompt labels it recorded."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.prompts: list[str] = []


@pytest.fixture
def sandbox() -> Iterator[FakeSandboxClient]:
    fake = FakeSandboxClient()
    try:
        yield fake
    finally:
        fake.close()


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> Ledger:
    """Captures the step-log rows and prompt labels instead of writing them (these tests have no database)."""
    book = Ledger()

    async def record(factory: object, ctx: StageContext, **row: Any) -> None:
        book.rows.append(row)

    async def log_prompt(factory: object, ctx: StageContext, prompt: Prompt) -> None:
        book.prompts.append(prompt.label)

    async def ensure_workspace(*args: object, **kwargs: object) -> None:
        return None

    monkeypatch.setattr(audit_module, "record", record)
    monkeypatch.setattr(planner, "log_prompt", log_prompt)
    monkeypatch.setattr(planner, "ensure_workspace", ensure_workspace)
    return book


class _Rig:
    def __init__(self, sandbox: FakeSandboxClient, tmp_path: Path) -> None:
        self.sandbox = sandbox
        self.settings = _settings(tmp_path)

    def tools(self, work_item_id: uuid.UUID) -> WorkspaceTools:
        return WorkspaceTools(self.sandbox, work_item_id, RepoPolicy())

    async def run(
        self,
        *scripts: Any,
        at_round: int = 1,
        previous: tuple[PreviousOutcome, ...] = (),
        history: RetryHistorySource = _no_history,
        kb: KnowledgeBaseClient | None = None,
    ) -> tuple[StageOutcome, ScriptedLoop]:
        loop = ScriptedLoop(*scripts)
        stage = PlannerStage(
            loop,
            self.sandbox,
            None,  # type: ignore[arg-type]
            self.tools,
            self.settings,
            knowledge_base=kb,
            history=history,
        )
        ctx = _ctx(at_round, previous)
        await self.sandbox.create_workspace(ctx.work_item.id)
        self.sandbox.seed(ctx.work_item.id, TREE)
        return await stage.run(ctx), loop


@pytest.fixture
def rig(sandbox: FakeSandboxClient, tmp_path: Path) -> _Rig:
    return _Rig(sandbox, tmp_path)


def _labels(loop: ScriptedLoop) -> set[str]:
    return {b.label for b in loop.calls[0].prompts.context}


async def test_pre_qa_reproduction_reaches_the_planner_as_a_data_block(rig: _Rig, ledger: Ledger) -> None:
    pre = PRE_QA.model_copy(update={"evidence": f"the header was Bearer {SECRET}"})

    async def script(call: LoopCall) -> None:
        await _finish(call, _plan())

    outcome, loop = await rig.run(script, previous=(PreviousOutcome(Stage.PRE_QA, 1, pre),))

    assert isinstance(outcome, PlanReady)
    text = {b.label: b.text for b in loop.calls[0].prompts.context}["pre-qa-reproduction"]
    assert "1. GET /cart/1/total" in text and "2. compare with the item prices" in text
    assert "Error signature: WrongTotal:shop.total.compute_total" in text
    assert "- GET /cart/1/total returns 100 (read-only checkable: yes)" in text
    assert "- the order e-mail shows 100 (read-only checkable: no)" in text
    assert SECRET not in text


async def test_an_item_that_never_went_through_pre_qa_gets_no_pre_qa_section(
    rig: _Rig, ledger: Ledger
) -> None:
    async def script(call: LoopCall) -> None:
        await _finish(call, _plan())

    _, loop = await rig.run(script)

    assert "pre-qa-reproduction" not in _labels(loop)


async def test_a_retry_gets_the_sub_ledger_capped_and_what_post_qa_saw(rig: _Rig, ledger: Ledger) -> None:
    history = RetryHistory(
        sub_ledger={"incident_key": "INC-1", "attempts": [{"round": 1, "notes": "x" * 20_000}]},
        post_qa_details="the total is still short on /cart/1",
    )

    async def script(call: LoopCall) -> None:
        await _finish(call, _plan())

    outcome, loop = await rig.run(script, at_round=2, history=_given(history))

    assert isinstance(outcome, PlanReady)
    blocks = {b.label: b.text for b in loop.calls[0].prompts.context}
    assert blocks["sub-ledger"].startswith('{"attempts": [{"notes": "xxx')
    assert len(blocks["sub-ledger"]) <= 8000
    assert "still short on /cart/1" in blocks["post-qa-failure"]
    assert "retry (round 2)" in loop.calls[0].prompts.task
    (retry_row,) = [r for r in ledger.rows if r["decision"] == "retry history read"]
    assert retry_row["rationale"] == "round 2; sub ledger yes; post QA details yes"


async def test_a_post_qa_failure_makes_even_the_first_round_a_retry(rig: _Rig, ledger: Ledger) -> None:
    history = RetryHistory(post_qa_details="the page still shows the old total")

    async def script(call: LoopCall) -> None:
        await _finish(call, _plan())

    _, loop = await rig.run(script, at_round=1, history=_given(history))

    assert {"post-qa-failure"} <= _labels(loop) and "sub-ledger" not in _labels(loop)


async def test_a_first_round_is_not_told_the_sub_ledger(rig: _Rig, ledger: Ledger) -> None:
    history = RetryHistory(sub_ledger={"incident_key": "INC-1", "attempts": []})

    async def script(call: LoopCall) -> None:
        await _finish(call, _plan())

    _, loop = await rig.run(script, at_round=1, history=_given(history))

    assert not ({"sub-ledger", "post-qa-failure"} & _labels(loop))


async def test_a_new_item_for_a_reopened_incident_gets_the_earlier_attempts(
    rig: _Rig, ledger: Ledger
) -> None:
    earlier: dict[str, JsonValue] = {
        "work_item_id": "00000000-0000-0000-0000-00000000beef",
        "final_status": "RESOLVED",
    }
    history = RetryHistory(sub_ledger={"incident_key": "INC-1", "attempts": [earlier], "status": "reopened"})

    async def script(call: LoopCall) -> None:
        await _finish(call, _plan())

    _, loop = await rig.run(script, at_round=1, history=_given(history))

    assert "sub-ledger" in _labels(loop)


async def test_an_unreadable_history_does_not_stop_a_retry(rig: _Rig, ledger: Ledger) -> None:
    async def broken(ctx: StageContext) -> RetryHistory:
        raise RuntimeError("database down")

    async def script(call: LoopCall) -> None:
        await _finish(call, _plan())

    outcome, loop = await rig.run(script, at_round=2, history=broken)

    assert isinstance(outcome, PlanReady)
    assert "sub-ledger" not in _labels(loop)
    assert ("retry history unavailable", "RuntimeError") in [
        (r["decision"], r["rationale"]) for r in ledger.rows
    ]


async def test_kb_search_is_offered_and_asks_about_this_repository(rig: _Rig, ledger: Ledger) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        result = {
            "id": "kb-1",
            "title": "Total drops the last item",
            "summary": "s",
            "cause": "c",
            "fix": "f",
            "score": 0.9,
        }
        return httpx.Response(200, json={"results": [result]})

    kb = KnowledgeBaseClient(
        base_url="http://aegis.test",
        signer=SIGNER,
        service_id="aegis-sdlc",
        http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    async def script(call: LoopCall) -> None:
        assert "kb_search" in call.tools
        found = await call.use("kb_search", query="total drops the last item")
        assert "Total drops the last item" in found.text
        await _finish(call, _plan())

    outcome, _ = await rig.run(script, kb=kb)

    assert isinstance(outcome, PlanReady)
    assert json.loads(seen[0].content) == {
        "query": "total drops the last item",
        "top_k": 5,
        "app_id": "acme/shop",
    }


async def test_without_a_knowledge_base_kb_search_says_so(rig: _Rig, ledger: Ledger) -> None:
    async def script(call: LoopCall) -> None:
        assert (await call.use("kb_search", query="total")).text == UNAVAILABLE
        await _finish(call, _plan())

    outcome, _ = await rig.run(script)

    assert isinstance(outcome, PlanReady)


@pytest.mark.parametrize(
    ("entry", "needle"),
    [
        ({"path": "tests/test_cart.py", "why": "x"}, "may only add a new test file"),
        ({"path": "tests/test_cart.py", "change": "create", "why": "x"}, "already exists"),
        ({"path": "tests/helpers.py", "change": "create", "why": "x"}, "may only add a new test file"),
        ({"path": "conftest.py", "change": "create", "why": "x"}, "test configuration"),
        ({"path": "pyproject.toml", "why": "x"}, "test configuration"),
        ({"path": ".github/workflows/ci.yml", "why": "x"}, "protected"),
    ],
)
async def test_the_file_list_keeps_existing_tests_ci_and_build_files_from_the_coder(
    rig: _Rig, ledger: Ledger, entry: dict[str, str], needle: str
) -> None:
    async def script(call: LoopCall) -> None:
        problem = await call.finish(_plan(affected_files=[entry]))
        assert problem is not None and needle in problem
        await _finish(call, _plan())

    outcome, _ = await rig.run(script)

    assert isinstance(outcome, PlanReady) and outcome.affected_files == ["shop/total.py"]


async def test_a_new_test_file_is_accepted_for_the_coder_to_write(rig: _Rig, ledger: Ledger) -> None:
    files = [
        {"path": "tests/test_total_last_item.py", "change": "create", "why": "regression test"},
        {"path": "shop/total.py", "why": "the bug"},
    ]

    async def script(call: LoopCall) -> None:
        await _finish(call, _plan(affected_files=files))

    outcome, _ = await rig.run(script)

    assert isinstance(outcome, PlanReady)
    assert outcome.affected_files == ["tests/test_total_last_item.py", "shop/total.py"]


async def test_technical_checks_sit_beside_the_criteria_in_the_plan(rig: _Rig, ledger: Ledger) -> None:
    async def script(call: LoopCall) -> None:
        await _finish(call, _plan(technical_checks=["the existing tests in shop/ still pass"]))

    outcome, _ = await rig.run(script)

    assert isinstance(outcome, PlanReady)
    assert "Acceptance criteria:\n- total includes the last item" in outcome.plan
    assert "Technical checks:\n- the existing tests in shop/ still pass" in outcome.plan
    assert outcome.reason is None


async def test_the_plan_decision_records_no_reproducibility_and_the_prompt_is_v3(
    rig: _Rig, ledger: Ledger
) -> None:
    async def script(call: LoopCall) -> None:
        await _finish(call, _plan())

    await rig.run(script)

    decisions = [row for row in ledger.rows if row["kind"] is StepKind.DECISION]
    assert [row["decision"] for row in decisions] == ["plan ready"]
    assert "reproducible" not in decisions[0]["output"]
    assert ledger.prompts == ["planner.v3"]


def test_the_finish_asks_nothing_about_reproducibility() -> None:
    properties = planner_schema()["properties"]
    assert isinstance(properties, dict)
    assert "reproducible" not in properties and "technical_checks" in properties
    with pytest.raises(ValidationError):
        PlannerFinish.model_validate({**PLAN_DATA, "reproducible": True})


def test_the_prompt_is_v3_on_the_v2_preamble_and_says_nothing_of_reproducibility() -> None:
    prompt = load_prompt("planner", planner.PROMPT_VERSION, preamble=planner.PREAMBLE_VERSION)

    assert prompt.label == "planner.v3" and prompt.text.startswith("# Data handling rules")
    assert "reproducible" not in prompt.text.lower()
    assert "pre-qa-reproduction" in prompt.text and "technical_checks" in prompt.text
