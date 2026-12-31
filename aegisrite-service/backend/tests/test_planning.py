"""Planning's one model call (Aegis v2 B4): what it asks, how its answer is read and checked.

No database. The three kinds of answer (an action plan, a code change needed, no plan), the
catalog check with A08, the instruction quoted as data, the tier that can only tighten, and the
labelled evaluation's harness.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from app.ai.gateway import LLMGateway
from app.ai.models import no_model, stand_in
from app.ai.providers import StubProvider
from app.models.catalog import Action
from app.remediation import evaluate as evaluation
from app.remediation import planning
from app.remediation.fit import PlanFit, threshold
from app.remediation.planning import (
    ACTION_PLAN,
    CODE_CHANGE_NEEDED,
    NO_PLAN,
    Planned,
    PlanningFacts,
    plan_steps,
    plan_with_model,
    skipped_reason,
    stricter_tier,
)
from app.services.packs import PACKS_DIR, read_pack
from app.services.plans import PlanError, PlanStep, check_parameters

PACK = read_pack(PACKS_DIR / "ritesync")
CATALOG: list[Action] = [evaluation._row(Action, a) for a in PACK.actions]
EVAL_SET = Path(__file__).resolve().parents[2] / "packs" / "ritesync" / "eval" / "planning.jsonl"


def action(code: str) -> Action:
    return next(a for a in CATALOG if a.code == code)


def facts(**changes: Any) -> PlanningFacts:
    base: dict[str, Any] = {
        "product": "RITESYNC",
        "incident": {"rule": "U01", "entity": "ui"},
        "evidence": ["2026-10-29T09:00:00Z error edge: connect() failed to upstream ui"],
        "starting_plan": None,
        "rule": None,
        "catalog": CATALOG,
    }
    return PlanningFacts(**(base | changes))


def answer(kind: str = ACTION_PLAN, **changes: Any) -> dict[str, Any]:
    found: dict[str, Any] = {
        "cause": "The ui container is stopped, so the edge cannot reach it.",
        "kind": kind,
        "steps": [],
        "starting_plan_resolves_cause": "not_applicable",
        "fit_score": 0.85,
        "tier": "approve",
        "reasoning": "The edge cannot reach the ui container, which is stopped.",
        "concerns": [],
    }
    if kind == ACTION_PLAN:
        found["steps"] = [{"code": "A08", "parameters": {"service": "ui"}}]
    if kind == CODE_CHANGE_NEEDED:
        found["code_change"] = "OrderMapper.map must handle a null customer name (line 212)."
    if kind == NO_PLAN:
        found["no_plan_reason"] = "Two GC warnings and nothing failing: not enough to act on."
    return found | changes


def model(*answers: dict[str, Any]) -> LLMGateway:
    return LLMGateway(stand_in().config, provider=StubProvider(replies=list(answers)))


async def plan(*answers: dict[str, Any], **changes: Any) -> Planned:
    return await plan_with_model(model(*answers), facts(**changes), budget_seconds=5)


# --- A08 in the catalog -------------------------------------------------------------------------


def test_a08_restarts_a_service_and_needs_one() -> None:
    a08 = action("A08")
    assert a08.name == "Restart service" and a08.enabled
    assert a08.parameters_schema["required"] == ["service"]
    check_parameters(PlanStep("A08", {"service": "ui"}), a08)
    for wrong in ({}, {"service": "ui", "force": "yes"}, {"service": "UI; rm -rf /"}):
        with pytest.raises(PlanError) as caught:
            check_parameters(PlanStep("A08", wrong), a08)
        assert caught.value.reason == "invalid_parameters"


# --- the three kinds of answer ------------------------------------------------------------------


async def test_an_action_plan_is_read_with_its_actions_and_score() -> None:
    planned = await plan(answer(fit_score=0.912))
    assert (planned.kind, planned.skipped, planned.tier) == (ACTION_PLAN, None, "approve")
    assert planned.steps == [PlanStep("A08", {"service": "ui"})]
    assert [a.code for a in planned.actions] == ["A08"]
    assert planned.fit_score == 0.91 and planned.fit.checked
    assert planned.fit.reasoning.startswith("The edge cannot reach")


async def test_a_code_change_needed_carries_its_description() -> None:
    planned = await plan(answer(CODE_CHANGE_NEEDED, tier="human"))
    assert (planned.kind, planned.steps, planned.tier) == (CODE_CHANGE_NEEDED, [], "human")
    assert planned.code_change == "OrderMapper.map must handle a null customer name (line 212)."
    assert planned.no_plan_reason is None


async def test_no_plan_carries_its_reason() -> None:
    planned = await plan(answer(NO_PLAN, tier="human"))
    assert (planned.kind, planned.steps) == (NO_PLAN, [])
    assert planned.no_plan_reason and planned.no_plan_reason.startswith("Two GC warnings")


async def test_parameter_values_that_are_numbers_are_read_as_strings() -> None:
    planned = await plan(
        answer(
            steps=[{"code": "A04", "parameters": {"table": "PO_LINES_ALL", "max_rewind_hours": 24}}]
        )
    )
    assert planned.steps == [PlanStep("A04", {"table": "PO_LINES_ALL", "max_rewind_hours": "24"})]


async def test_a_plan_can_have_several_steps_in_order() -> None:
    steps = [
        {"code": "A06", "parameters": {"table": "GL_JE_LINES"}},
        {"code": "A03", "parameters": {"table": "GL_JE_LINES"}},
    ]
    planned = await plan(answer(steps=steps))
    assert [s.code for s in planned.steps] == ["A06", "A03"]


# --- what can't be used --------------------------------------------------------------------------


async def test_a_step_outside_the_catalog_is_asked_again_then_dropped() -> None:
    bad = answer(steps=[{"code": "A99", "parameters": {}}])
    fixed = await plan(bad, answer())
    assert fixed.kind == ACTION_PLAN and fixed.skipped is None

    refused = await plan(bad, bad)
    assert (refused.kind, refused.skipped) == (None, "invalid")


async def test_parameters_that_do_not_fit_the_action_are_asked_again() -> None:
    bad = answer(steps=[{"code": "A08", "parameters": {"container": "ui"}}])
    planned = await plan(bad, answer())
    assert planned.steps == [PlanStep("A08", {"service": "ui"})]
    assert (await plan(bad, bad)).skipped == "invalid"


async def test_a_disabled_action_is_not_in_the_catalog() -> None:
    off = Action(**{c.name: getattr(action("A08"), c.name) for c in Action.__table__.columns})
    off.enabled = False
    assert (await plan(answer(), answer(), catalog=[off])).skipped == "invalid"


async def test_each_kind_needs_what_it_is() -> None:
    no_steps = answer(steps=[])
    assert (await plan(no_steps, no_steps)).skipped == "invalid"
    thin_code = answer(CODE_CHANGE_NEEDED, code_change="fix it")
    assert (await plan(thin_code, thin_code)).skipped == "invalid"
    no_reason = answer(NO_PLAN, no_plan_reason="")
    assert (await plan(no_reason, no_reason)).skipped == "invalid"


async def test_a_low_score_must_name_its_concerns() -> None:
    doubt = answer(fit_score=0.2)
    planned = await plan(doubt, {**doubt, "concerns": ["The evidence is about a lock"]})
    assert planned.fit.doubtful and planned.fit.concerns == ["The evidence is about a lock"]
    assert (await plan(doubt, doubt)).skipped == "invalid"


OWN = [PlanStep("A08", {"service": "ui"})]
KNOWN = {
    "starting_plan": [{"code": "A08", "parameters": {"service": "ui"}, "preview": "Restart ui"}],
    "starting_steps": OWN,
    "rule": "F09 (a known fault)",
}


async def test_the_rules_plan_the_model_says_leaves_the_cause_cannot_score_as_fitting() -> None:
    # Concerns that contradict the plan beside a high score: the call holds the score below the
    # doubtful threshold, so the plan waits for a person.
    contradicted = answer(
        fit_score=0.9,
        starting_plan_resolves_cause="no",
        concerns=["The same error returns on the next run: the plan does not change the cause"],
    )
    planned = await plan(contradicted, **KNOWN)
    assert planned.fit.doubtful and planned.fit_score == round(threshold() - 0.01, 2)
    assert planned.fit.concerns and planned.same_as(OWN)


async def test_the_cap_only_lowers_and_only_applies_to_the_plan_it_judged() -> None:
    low = answer(fit_score=0.3, starting_plan_resolves_cause="no", concerns=["Another cause"])
    assert (await plan(low, **KNOWN)).fit_score == 0.3
    for resolves in ("yes", "unsure"):
        high = answer(fit_score=0.9, starting_plan_resolves_cause=resolves)
        assert (await plan(high, **KNOWN)).fit_score == 0.9
    # A different plan, a code change or no plan is scored for itself, not capped.
    other = answer(
        fit_score=0.9,
        starting_plan_resolves_cause="no",
        steps=[{"code": "A08", "parameters": {"service": "edge"}}],
        concerns=["The rule's plan restarts the wrong service"],
    )
    assert (await plan(other, **KNOWN)).fit_score == 0.9
    code = answer(
        CODE_CHANGE_NEEDED, fit_score=0.9, starting_plan_resolves_cause="no", concerns=["Code"]
    )
    assert (await plan(code, **KNOWN)).fit_score == 0.9
    # Without a starting plan there is nothing to keep.
    assert (
        await plan(answer(fit_score=0.9, starting_plan_resolves_cause="no", concerns=["x y"]))
    ).fit_score == 0.9


async def test_a_starting_plan_that_does_not_remove_the_cause_is_explained() -> None:
    no_concerns = answer(fit_score=0.9, starting_plan_resolves_cause="no")
    fixed = {**no_concerns, "concerns": ["The cause would remain"]}
    assert (await plan(no_concerns, no_concerns, **KNOWN)).skipped == "invalid"
    assert (await plan(no_concerns, fixed, **KNOWN)).fit.concerns == ["The cause would remain"]


async def test_the_prompt_makes_the_model_check_the_plan_against_the_evidence() -> None:
    provider = StubProvider(replies=[answer()])
    start = [{"code": "A01", "parameters": {"table": "T"}, "preview": "Re-queue T"}]
    await plan_with_model(
        LLMGateway(stand_in().config, provider=provider),
        facts(starting_plan=start, rule="F03 (a known fault)"),
        budget_seconds=5,
    )
    system = provider.requests[0].messages[1]["content"]
    for must in (
        "`cause`",
        "starting_plan_resolves_cause",
        "the same failure comes back",
        "never a note",
    ):
        assert must in system
    assert f"below {threshold()}" in system and "${" not in system


def test_a_skipped_plan_always_says_why() -> None:
    assert skipped_reason("timeout", 20) == "Planning timed out after 20 s"
    assert skipped_reason("timeout", 15.5) == "Planning timed out after 15.5 s"
    for skipped in ("invalid", "no_model", "model_down", "unreachable", "error_status"):
        assert len(skipped_reason(skipped, 20)) > 20


def test_the_planning_budget_is_the_example_settings_twenty_seconds() -> None:
    example = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
    assert "REMEDIATION_FIT_SECONDS=20" in example.splitlines()


async def test_without_a_model_nothing_is_asked() -> None:
    planned = await plan_with_model(LLMGateway(no_model("none linked")), facts(), budget_seconds=5)
    assert (planned.kind, planned.skipped) == (None, "no_model")
    assert planned.fit_score is None


# --- what the model reads ------------------------------------------------------------------------


async def test_the_instruction_the_evidence_and_the_diagnosis_go_as_quoted_data() -> None:
    provider = StubProvider(replies=[answer()])
    await plan_with_model(
        LLMGateway(stand_in().config, provider=provider),
        facts(
            instruction="Restart the edge service instead.",
            explanation="The ui is stopped.",
            scope={"affected_boxes": ["Ritesync UI"]},
            earlier_rounds=[{"round": 1, "kind": ACTION_PLAN, "plan": [{"code": "A08"}]}],
        ),
        budget_seconds=5,
    )
    [request] = provider.requests
    quoted = {
        m["content"].split("\n", 1)[0]: m["content"]
        for m in request.messages
        if "<<<DATA" in m["content"]
    }
    text = "\n".join(quoted.values())
    assert "the person's instruction" in text and "Restart the edge service instead." in text
    assert "the incident's evidence lines" in text and "connect() failed" in text
    assert "the diagnosis's scope" in text and "Ritesync UI" in text
    system = request.messages[1]["content"]  # after the global rules
    assert "rejected the previous plan" in system
    assert "Restart the edge service instead." not in system
    header = next(m["content"] for m in request.messages if m["content"].startswith("Incident,"))
    assert '"earlier_rounds"' in header


async def test_a_known_faults_plan_is_the_starting_point_and_a_new_anomaly_has_none() -> None:
    known = StubProvider(replies=[answer()])
    start = [{"code": "A01", "parameters": {"table": "INV_SUPPLY"}, "preview": "Re-queue"}]
    await plan_with_model(
        LLMGateway(stand_in().config, provider=known),
        facts(starting_plan=start, rule="F01 (502 Bad Gateway on one table)"),
        budget_seconds=5,
    )
    new = StubProvider(replies=[answer()])
    await plan_with_model(LLMGateway(stand_in().config, provider=new), facts(), budget_seconds=5)
    known_system = known.requests[0].messages[1]["content"]
    assert "starting_plan" in known_system and "F01 (502 Bad Gateway on one table)" in known_system
    assert "No known fault matched" in new.requests[0].messages[1]["content"]
    assert "rejected the previous plan" not in known_system


def test_the_planning_prompts_keep_code_changes_for_code_defects() -> None:
    prompts = Path(planning.__file__).parent.parent / "prompts" / "planning"
    for name in ("plan_system.md", "plan_known.md", "plan_new.md", "fit_system.md"):
        text = (prompts / name).read_text(encoding="utf-8").lower()
        assert "credential" in text, name
    system = (prompts / "plan_system.md").read_text(encoding="utf-8")
    code_change = next(x for x in system.splitlines() if x.startswith("- code_change_needed"))
    assert "only when the evidence shows a defect" in code_change
    assert "code or SQL" in code_change
    assert "configuration" not in code_change.lower()  # a setting is not a code defect
    no_plan = next(x for x in system.splitlines() if x.startswith("- no_plan"))
    for word in ("credentials", "expired passwords or certificates", "permissions", "capacity"):
        assert word in no_plan
    assert "infrastructure" in no_plan and "outside system" in no_plan
    assert "what a person must do" in no_plan
    known = (prompts / "plan_known.md").read_text(encoding="utf-8")
    assert "not a code defect" in known and "no_plan" in known


def test_the_tier_can_only_tighten() -> None:
    assert stricter_tier("auto", "approve") == "approve"
    assert stricter_tier("approve", "auto", None) == "approve"
    assert stricter_tier("auto", "human") == "human"
    assert stricter_tier("approve", "investigate") == "investigate"
    assert stricter_tier(None) == "approve"


def test_a_plan_is_the_faults_own_only_when_its_steps_are_identical() -> None:
    own = [PlanStep("A01", {"table": "T"})]
    planned = Planned(kind=ACTION_PLAN, steps=[PlanStep("A01", {"table": "T"})])
    assert planned.same_as(own)
    assert not Planned(kind=ACTION_PLAN, steps=[PlanStep("A01", {"table": "U"})]).same_as(own)
    assert not planned.same_as(None)


def test_plan_steps_name_the_problem() -> None:
    with pytest.raises(PlanError, match="at least one step"):
        plan_steps([], CATALOG)
    with pytest.raises(PlanError, match="A99"):
        plan_steps([{"code": "A99", "parameters": {}}], CATALOG)


async def test_the_stand_in_model_keeps_the_faults_plan_and_offers_nothing_otherwise() -> None:
    llm = stand_in(planning.STUB_RESPONDERS)
    start = [{"code": "A01", "parameters": {"table": "INV_SUPPLY"}}]
    kept = await plan_with_model(llm, facts(starting_plan=start, rule="F01 (x)"), budget_seconds=5)
    assert kept.kind == ACTION_PLAN and kept.steps == [PlanStep("A01", {"table": "INV_SUPPLY"})]
    none = await plan_with_model(llm, facts(), budget_seconds=5)
    assert none.kind == NO_PLAN


# --- the evaluation's harness ---------------------------------------------------------------------


def test_the_labelled_set_has_twelve_cases_two_of_each_kind() -> None:
    cases = evaluation.read_cases(EVAL_SET)
    assert len(cases) == evaluation.CASES == 12
    counts = {c: sum(case.category == c for case in cases) for c in evaluation.CATEGORIES}
    assert counts == dict.fromkeys(evaluation.CATEGORIES, 2)
    assert len({case.id for case in cases}) == 12
    for case in cases:
        if case.expected_kind == ACTION_PLAN:
            assert case.expected_plans, case.id
            for codes in case.expected_plans:
                assert set(codes) <= {a.code for a in CATALOG}, case.id


def test_every_case_builds_its_facts_from_the_pack() -> None:
    for case in evaluation.read_cases(EVAL_SET):
        built = evaluation.build_facts(case, PACK, "DEV")
        assert built.catalog and built.evidence
        if case.category in ("fits", "no_fit"):
            assert built.starting_plan, case.id  # the fault's plan is the starting point
        if case.category in ("new_anomaly", "code_change", "no_plan"):
            assert built.starting_plan is None, case.id
        assert (built.instruction is not None) == (case.category == "instruction")
        if case.category == "instruction":
            assert built.earlier_rounds, case.id


def right_answer(case: evaluation.Case) -> dict[str, Any]:
    if case.expected_kind == CODE_CHANGE_NEEDED:
        return answer(CODE_CHANGE_NEEDED)
    if case.expected_kind == NO_PLAN:
        return answer(NO_PLAN)
    codes = case.expected_plans[0]
    steps = [
        {"code": c, "parameters": case.expected_params.get(c) or {"table": case.entity}}
        for c in codes
    ]
    fit = 0.2 if case.category == "no_fit" else 0.9
    return answer(steps=steps, fit_score=fit, concerns=["a concern"] if fit < threshold() else [])


async def test_a_model_that_answers_every_case_right_passes_the_evaluation() -> None:
    cases = evaluation.read_cases(EVAL_SET)
    llm = model(*[right_answer(c) for c in cases])
    report = await evaluation.evaluate(cases, PACK, llm)
    wrong = [(s.case.id, s.note) for s in report.scored if not s.right]
    assert wrong == []
    assert report.passed and report.right == 12 and report.unusable == 0
    text = evaluation.render_report(report, label_set="planning.jsonl", model="scripted")
    assert "PASSED" in text and "| instruction | 2 of 2 |" in text


async def test_the_stand_in_model_fails_the_evaluation_on_purpose() -> None:
    cases = evaluation.read_cases(EVAL_SET)
    report = await evaluation.evaluate(cases, PACK, stand_in(planning.STUB_RESPONDERS))
    assert not report.passed


async def test_an_unreachable_model_fails_the_evaluation() -> None:
    cases = evaluation.read_cases(EVAL_SET)
    report = await evaluation.evaluate(cases, PACK, LLMGateway(no_model("none linked")))
    assert report.unusable == 12 and not report.passed


def test_scoring_each_kind() -> None:
    by_id = {c.id: c for c in evaluation.read_cases(EVAL_SET)}
    fits = by_id["pl-fits-f01-inv-supply"]
    plan_a01 = [PlanStep("A01", {"table": fits.entity})]

    def fit(score: float) -> Planned:
        return Planned(kind=ACTION_PLAN, steps=plan_a01, fit=PlanFit(True, score, "x" * 12, ["c"]))

    assert evaluation.score(fits, fit(0.9))[0]
    assert not evaluation.score(fits, fit(0.3))[0]  # a plan that fits scored low

    no_fit = by_id["pl-nofit-f01-lock"]
    assert not evaluation.score(no_fit, fit(0.9))[0]  # just confirmed the plan
    assert evaluation.score(no_fit, fit(0.3))[0]
    assert evaluation.score(no_fit, Planned(kind=NO_PLAN))[0]  # gave something else

    # A no_fit case whose cause only a person can fix wants no_plan, not just "not the plan".
    credentials = by_id["pl-nofit-f03-credentials"]
    assert credentials.expected_kind == NO_PLAN
    assert evaluation.score(credentials, Planned(kind=NO_PLAN))[0]
    assert not evaluation.score(credentials, Planned(kind=CODE_CHANGE_NEEDED))[0]
    assert not evaluation.score(credentials, fit(0.3))[0]  # another plan is not no_plan
    assert not evaluation.score(credentials, fit(0.9))[0]

    instruction = by_id["pl-instr-other-service"]
    wrong_service = Planned(
        kind=ACTION_PLAN,
        steps=[PlanStep("A08", {"service": "ui"})],
        fit=PlanFit(True, 0.9, "x" * 12, []),
    )
    right_service = Planned(
        kind=ACTION_PLAN,
        steps=[PlanStep("A08", {"service": "edge"})],
        fit=PlanFit(True, 0.9, "x" * 12, []),
    )
    assert not evaluation.score(instruction, wrong_service)[0]
    assert evaluation.score(instruction, right_service)[0]
    assert not evaluation.score(by_id["pl-code-npe-mapper"], Planned(kind=NO_PLAN))[0]


def test_the_evaluation_reads_an_openai_compatible_model_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in (evaluation.ENV_BASE_URL, evaluation.ENV_MODEL, evaluation.ENV_API_KEY):
        monkeypatch.delenv(name, raising=False)
    assert evaluation.env_gateway() is None

    monkeypatch.setenv(evaluation.ENV_BASE_URL, "http://models.test:4000/v1")
    with pytest.raises(SystemExit):
        evaluation.env_gateway()
    monkeypatch.setenv(evaluation.ENV_MODEL, "qwen3.6")
    monkeypatch.setenv(evaluation.ENV_API_KEY, "not-a-real-key")
    gateway = evaluation.env_gateway()
    assert gateway is not None
    config = gateway.config
    assert (config.provider, config.base_url, config.model) == (
        "openai",
        "http://models.test:4000/v1",
        "qwen3.6",
    )
    assert config.api_key == "not-a-real-key" and "not-a-real-key" not in repr(config)


def test_the_set_file_is_json_lines() -> None:
    for line in EVAL_SET.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            assert json.loads(line)["id"].startswith("pl-")
