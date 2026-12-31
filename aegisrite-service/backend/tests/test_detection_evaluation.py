"""The Detection evaluation (story 16, AC3): the labelled set, the scoring and the gate."""

from pathlib import Path
from typing import Any

from app.ai.gateway import LLMGateway
from app.ai.providers import ProviderRequest, StubProvider
from app.detection.agent import CANDIDATE_HEADER, TASK, stub_classify
from app.detection.evaluate import (
    Case,
    Report,
    evaluate,
    read_cases,
    render_report,
    score,
)
from app.detection.types import AgentVerdict
from app.services.packs import KNOWLEDGE_PACKS_DIR
from app.settings.model import ModelConfig
from tests.test_detection_agent import FixedKnowledge, OfflineAgent

SEED = KNOWLEDGE_PACKS_DIR / "ritesync" / "eval" / "detection.jsonl"
RULES = {
    "F01": "502 Bad Gateway on one table",
    "F03": "Invalid BIPSessionToken",
    "F04": 'Leftover data model: ".xdm already exists"',
    "F05": "WMS CSV fetch returns 404",
    "F19": "\"Incorrect syntax near ','\" on insert",
    "F20": "Duplicates by primary key",
    "F21": "Duplicates by ROW_ID",
}


class SeedAgent(OfflineAgent):
    async def _rules(self, product: str) -> dict[str, str]:
        return RULES


def agent(provider: StubProvider) -> SeedAgent:
    config = ModelConfig("stub", "", "", None, 20, 40, 24_000, 3, 60)
    llm = LLMGateway(config, provider=provider)
    return SeedAgent(None, llm=llm, knowledge=FixedKnowledge(), threshold=0.75)  # type: ignore[arg-type]


def cases() -> dict[str, Case]:
    return {case.id: case for case in read_cases(SEED, "RITESYNC")}


def test_the_seed_set_reads_into_valid_candidates() -> None:
    seed = cases()
    assert len(seed) == 11
    f03 = seed["doc-f03-session"]
    assert (f03.candidate.kind, f03.candidate.rule_code, f03.candidate.match) == (
        "rule_match",
        "F03",
        "full",
    )
    assert (f03.expected_outcome, f03.expected_rule) == ("known_fault", "F03")
    assert seed["dev-ui-probe"].expected_outcome == "noise"
    # Ids are stable, so a report can be compared run to run.
    assert (
        read_cases(SEED, "RITESYNC")[0].candidate.id == read_cases(SEED, "RITESYNC")[0].candidate.id
    )


def verdict(**fields: Any) -> AgentVerdict:
    return AgentVerdict(available=True, reason="decided", confidence=0.9, **fields)


def test_scoring_a_known_fault() -> None:
    case = cases()["doc-f03-session"]
    right = score(case, verdict(outcome="known_fault", rule_code="F03"))
    wrong = score(case, verdict(outcome="known_fault", rule_code="F01"))
    assert (right.correct, right.missed_known_fault) == (True, False)
    assert (wrong.correct, wrong.missed_known_fault) == (False, True)


def test_noise_on_an_exact_match_is_not_a_miss_thanks_to_g8() -> None:
    scored = score(cases()["doc-f03-session"], verdict(outcome="noise"))
    assert (scored.outcome, scored.rule_code, scored.missed_known_fault) == (
        "known_fault",
        "F03",
        False,
    )


def test_without_the_agent_the_fallback_is_scored() -> None:
    seed = cases()
    unavailable = AgentVerdict(available=False, reason="unavailable: timeout")
    f03 = score(seed["doc-f03-session"], unavailable)
    assert (f03.decided_by, f03.correct) == ("fallback", True)
    # The ROW_ID case says ROW_ID, so F21's own rule matched it: the fallback opens F21 (S2-04).
    rowid = score(seed["doc-f21-rowid"], unavailable)
    assert (rowid.rule_code, rowid.correct, rowid.missed_known_fault) == ("F21", True, False)


def answer_from_labels(labels: dict[str, Case]) -> Any:
    """A model that knows the labels: what the gate should pass."""
    by_signal = {c.candidate.evidence[0].signal_id: c for c in labels.values()}

    def respond(request: ProviderRequest) -> dict[str, Any]:
        import json

        facts: dict[str, Any] = {}
        for message in request.messages:
            if message["content"].startswith(CANDIDATE_HEADER):
                facts = json.loads(message["content"][len(CANDIDATE_HEADER) :])
        case = by_signal[facts["evidence_ids"][0]]
        return {
            "outcome": case.expected_outcome,
            "rule_code": case.expected_rule,
            "entity": None,
            "priority": None,
            "confidence": 0.9,
            "reasoning": "Knows the label, for the test.",
            "evidence_ids": facts["evidence_ids"],
            "solution": {"summary": "Whatever the label says.", "source": "agent", "citations": []},
        }

    return respond


async def test_a_model_that_gets_every_case_right_passes() -> None:
    labels = cases()
    stub = StubProvider(responders={TASK: answer_from_labels(labels)})
    report = await evaluate(agent(stub), list(labels.values()), budget_seconds=20)
    assert (report.precision, report.recall, report.noise_precision) == (1.0, 1.0, 1.0)
    assert report.missed == [] and report.passed


async def test_the_stand_in_model_fails_the_gate_as_it_should() -> None:
    """The stub turns every rule match into its rule and everything else into a new anomaly:
    it never recognises noise. (The ROW_ID duplicates are F21's own match now, review S2-04.)"""
    stub = StubProvider(responders={TASK: stub_classify})
    report = await evaluate(agent(stub), list(cases().values()), budget_seconds=20)
    assert not report.passed
    assert report.missed == []
    assert report.precision == 9 / 11
    assert report.confusion()[("noise", "new_anomaly")] == 2


def test_the_report_names_the_result_and_every_case(tmp_path: Path) -> None:
    labels = cases()
    report = Report(
        [
            score(labels["doc-f03-session"], verdict(outcome="known_fault", rule_code="F03")),
            score(labels["dev-ui-probe"], verdict(outcome="noise")),
        ]
    )
    text = render_report(report, label_set="seed", model="stub")
    assert "**Result:** PASSED" in text
    assert "| doc-f03-session | known_fault F03 | known_fault F03 | agent | yes |" in text
    assert "| Noise precision (its dismissals) | 100% |" in text
