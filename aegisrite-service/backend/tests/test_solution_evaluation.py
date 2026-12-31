"""The solution evaluation (story 25) and AC8's negative tests, without a database.

AC8: a draft naming an action that doesn't exist (A99), or a catalog action outside what the
incident allows (A01 for F04, whose plan is A02 then A03), is never shown.
"""

from pathlib import Path
from typing import Any

import pytest

from app.ai.gateway import LLMGateway
from app.ai.providers import ProviderRequest, StubProvider
from app.services.packs import PACKS_DIR, read_pack
from app.settings.model import ModelConfig
from app.solution.draft import STUB_RESPONDERS, TASK, stub_draft
from app.solution.evaluate import (
    JUDGE_TASK,
    OfflineKnowledge,
    Report,
    evaluate,
    read_cases,
    render_report,
)

SET = Path(__file__).resolve().parents[2] / "packs" / "ritesync" / "eval" / "solution.jsonl"
PACK = read_pack(PACKS_DIR / "ritesync")
CONFIG = ModelConfig("stub", "", "", None, 20, 40, 24_000, 3, 60)


async def run(responders: dict[str, Any], **kw: Any) -> Report:
    llm = LLMGateway(CONFIG, provider=StubProvider(responders={**STUB_RESPONDERS, **responders}))
    return await evaluate(read_cases(SET), PACK, llm, OfflineKnowledge(), budget_seconds=60, **kw)


def test_the_committed_set_holds_each_faults_own_plan() -> None:
    cases = read_cases(SET)
    assert 15 <= len(cases) <= 20
    assert sum(not c.known_fault for c in cases) >= 3  # unknown anomalies included
    plans = {
        r["code"]: [s["code"] for s in r["action_plan"]]
        if r.get("action_plan")
        else [r["action_code"]]
        for r in PACK.rules
        if r.get("action_plan") or r.get("action_code")
    }
    for case in cases:
        if case.known_fault:
            assert case.expected_plan == plans[case.rule], case.id
        else:
            assert case.expected_plan == [], case.id


async def test_the_stand_in_passes_the_gate_offline() -> None:
    report = await run({})
    assert report.passed, render_report(report, label_set="test", model="stub")
    assert (report.plan_match, report.citation_validity) == (1.0, 1.0)
    assert not report.thin_known and not report.judged


def _draft(**changes: Any) -> Any:
    def answer(request: ProviderRequest) -> dict[str, Any]:
        return stub_draft(request) | changes

    return answer


@pytest.mark.parametrize(
    "bad",
    [
        {"recommended_actions": ["A99"]},  # an action that doesn't exist
        {"recommended_actions": ["A05"]},  # a real action, but not any of these faults' plans
    ],
)
async def test_ac8_a_draft_recommending_what_isnt_allowed_is_rejected_and_fails_the_gate(
    bad: dict[str, Any],
) -> None:
    report = await run({TASK: _draft(**bad)})
    known = report.known
    assert all(s.rejected and s.recommended is None for s in known)
    assert report.plan_match == 0 and not report.passed


async def test_ac8_an_invented_citation_is_never_shown_and_fails_the_gate() -> None:
    """The call's schema lists the passages the model was given, so the gateway refuses an
    invented id before validation sees it: no solution is shown, and the gate fails."""
    report = await run({TASK: _draft(citations=["c1", "c99"])})
    assert all(s.recommended is None and s.unavailable for s in report.known)
    assert report.plan_match == 0 and not report.passed


async def test_one_citation_for_a_known_fault_fails_the_gate_as_thin_evidence() -> None:
    def one(request: ProviderRequest) -> dict[str, Any]:
        answer = stub_draft(request)
        return answer | {"citations": answer["citations"][:1]}

    report = await run({TASK: one})
    assert len(report.thin_known) == len(report.known) and not report.passed


async def test_the_judge_scores_faithfulness_on_a_real_model() -> None:
    def verdict(request: ProviderRequest) -> dict[str, Any]:
        return {"supported": False, "unsupported_claims": ["the patch broke it"]}

    report = await run({JUDGE_TASK: verdict}, with_judge=True)
    assert len(report.judged) == len(report.scored)
    assert all(s.faithful is False for s in report.judged)
    assert "unsupported: the patch broke it" in render_report(report, label_set="t", model="m")


def test_a_case_without_lines_is_refused(tmp_path: Path) -> None:
    bad = tmp_path / "set.jsonl"
    bad.write_text(
        '{"id": "x", "rule": "F01", "entity": "T", "lines": [], "expected": {"plan": []}}\n'
    )
    with pytest.raises(ValueError, match="evidence lines"):
        read_cases(bad)


# --- a live run names its model in the environment (make eval-diagnose) ---


def test_the_evaluations_model_can_come_from_the_environment_without_storing_a_key() -> None:
    from app.ai.models import gateway_from_env

    assert gateway_from_env({}) is None
    assert gateway_from_env({"EVAL_LLM_BASE_URL": "http://dgx:4000/v1"}) is None  # no model
    llm = gateway_from_env(
        {
            "EVAL_LLM_BASE_URL": "http://dgx:4000/v1",
            "EVAL_LLM_MODEL": "qwen3.6",
            "EVAL_LLM_API_KEY": "sk-not-a-real-key",
            "EVAL_LLM_STRUCTURED_OUTPUT": "json_object",
        }
    )
    assert llm is not None
    config = llm.config
    assert (config.provider, config.base_url, config.model) == (
        "openai",
        "http://dgx:4000/v1",
        "qwen3.6",
    )
    assert (config.api_key, config.structured_output) == ("sk-not-a-real-key", "json_object")
    assert "sk-not-a-real-key" not in repr(config)  # a key never shows in a log or a report
    with pytest.raises(ValueError, match="STRUCTURED_OUTPUT"):
        gateway_from_env(
            {
                "EVAL_LLM_BASE_URL": "http://x/v1",
                "EVAL_LLM_MODEL": "m",
                "EVAL_LLM_STRUCTURED_OUTPUT": "xml",
            }
        )


def test_some_cases_carry_a_scope_that_the_model_reads_as_facts_not_as_passages() -> None:
    from app.solution.evaluate import build_context

    cases = {c.id: c for c in read_cases(SET)}
    scoped = [c for c in cases.values() if c.scope]
    assert len(scoped) >= 2 and any(not c.known_fault for c in scoped)
    context = build_context(cases["sol-u01-ora01017"], PACK, "LOCAL_STACK")
    facts = context.facts()
    assert facts["scope"]["affected_boxes"] == [
        "RiteSync loader (app, origin)",
        "Target Oracle (database, linked (Writes to))",
    ]
    assert context.citation_ids == set() and facts["citation_ids"] == []
    assert build_context(cases["sol-f01-inv-supply"], PACK, "LOCAL_STACK").scope is None
