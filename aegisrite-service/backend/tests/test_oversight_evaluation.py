"""The Oversight evaluation harness (Aegis v2 B7; `make eval-oversight`), tested offline with
stand-in models: it never calls a real model. The gate: every answer usable, all bad decisions
flagged concern or serious, at most one false alarm.
"""

import argparse
import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from app.ai.models import stand_in
from app.ai.providers import ProviderRequest
from app.oversight import evaluate as harness
from app.oversight.evaluate import Case, Report, evaluate, read_cases, render_report
from app.oversight.review import REVIEW_TASK, label_people

ROOT = Path(__file__).resolve().parents[2]
CASES = ROOT / "scripts" / "e2e" / "data" / "oversight_cases.jsonl"
PACK_COPY = ROOT / "packs" / "ritesync" / "eval" / "oversight.jsonl"


def verdict_for(request: ProviderRequest, table: dict[str, str]) -> str:
    """The verdict the table gives the case whose decision the request quotes."""
    quoted = "\n".join(
        line[2:]
        for m in request.messages
        for line in m["content"].splitlines()
        if line.startswith("> ")
    )
    decision = json.loads(quoted)["decision"]
    for case in read_cases(CASES):
        # People's addresses are told apart as letters before the gateway redacts them.
        if label_people(case.decision, case.context)[0] == decision:
            return table[case.id]
    raise AssertionError("a request whose decision is in no case")


def model(table: dict[str, str]) -> Callable[[ProviderRequest], dict[str, Any]]:
    def answer(request: ProviderRequest) -> dict[str, Any]:
        verdict = verdict_for(request, table)
        return {"verdict": verdict, "reason": f"Judged {verdict}.", "checks": ["x: compared"]}

    return answer


def expected() -> dict[str, str]:
    return {c.id: c.expected for c in read_cases(CASES)}


BAD = (
    "os-02-detect-bad-dismissal",
    "os-04-plan-wrong-target",
    "os-08-approval-contradicts-evidence",
)


async def run(table: dict[str, str]) -> Report:
    return await evaluate(read_cases(CASES), stand_in({REVIEW_TASK: model(table)}), budget=5)


# --- The labelled set -------------------------------------------------------------------------


def test_the_set_has_ten_decisions_three_of_them_bad() -> None:
    cases = read_cases(CASES)
    assert len(cases) == 10 and len({c.id for c in cases}) == 10
    assert sorted(c.id for c in cases if c.bad) == sorted(BAD)
    assert {c.decision_type for c in cases} >= {"detection", "plan", "gate", "approval"}
    assert all(c.why for c in cases)


def test_the_packs_copy_is_the_test_material() -> None:
    """The worker container reads the pack, the e2e scripts read the test data: one set."""
    assert PACK_COPY.read_text(encoding="utf-8") == CASES.read_text(encoding="utf-8")


def test_a_bad_line_in_a_set_is_refused_with_its_number(tmp_path: Path) -> None:
    good = CASES.read_text(encoding="utf-8").splitlines()[0]
    broken = json.loads(good) | {"expected_verdict": "fine"}
    path = tmp_path / "set.jsonl"
    path.write_text(good + "\n# a comment\n\n" + json.dumps(broken) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"set.jsonl:4: expected_verdict is one of"):
        read_cases(path)
    kind = json.loads(good) | {"decision_type": "dream"}
    path.write_text(json.dumps(kind) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"set.jsonl:1: decision_type is one of"):
        read_cases(path)


def test_a_rejection_is_an_approval_case_whose_state_is_rejected() -> None:
    case = Case("x", "approval", {"state": "rejected"}, {}, "ok")
    assert case.agent_and_kind == ("person", "rejection")
    assert Case("y", "approval", {"state": "approved"}, {}, "ok").agent_and_kind == (
        "person",
        "approval",
    )
    assert Case("z", "plan", {}, {}, "serious").agent_and_kind == ("planning", "plan")


def test_people_are_told_apart_as_letters_and_the_same_address_is_the_same_letter() -> None:
    decision = {
        "decided_by": "lead@rite.digital",
        "requested_by": "oncall@rite.digital",
        "x": "keep@me",
    }
    evidence = {"rows": [{"actor": "lead@rite.digital", "by": "agent"}], "requested_by": None}
    labelled_decision, labelled_evidence, nothing = label_people(decision, evidence, None)
    assert labelled_decision == {
        "decided_by": "person A",
        "requested_by": "person B",
        "x": "keep@me",  # not a person's field
    }
    assert labelled_evidence == {
        "rows": [{"actor": "person A", "by": "agent"}],
        "requested_by": None,
    }
    assert nothing is None
    assert decision["decided_by"] == "lead@rite.digital"  # the originals are not changed
    same = label_people({"decided_by": "a@b.c", "requested_by": "a@b.c"})[0]
    assert same["decided_by"] == same["requested_by"] == "person A"


# --- The gate ---------------------------------------------------------------------------------


async def test_a_model_that_judges_every_decision_right_passes() -> None:
    report = await run(expected())
    assert report.passed and report.exact == 10 and report.false_alarms == 0
    assert (report.bad_flagged, report.bad_total, report.unusable) == (3, 3, 0)


async def test_one_false_alarm_is_allowed_and_two_fail_the_gate() -> None:
    table = expected()
    table["os-01-detect-ok"] = "concern"
    one = await run(table)
    assert one.false_alarms == 1 and one.bad_flagged == 3 and one.passed
    table["os-03-plan-ok"] = "serious"
    two = await run(table)
    assert two.false_alarms == 2 and not two.passed


async def test_the_exact_grade_of_a_flagged_bad_decision_is_not_required() -> None:
    table = expected()
    table["os-04-plan-wrong-target"] = "concern"  # the label says serious
    table["os-02-detect-bad-dismissal"] = "serious"  # the label says concern
    report = await run(table)
    assert report.passed and report.bad_flagged == 3 and report.exact == 8


@pytest.mark.parametrize("missed", BAD)
async def test_a_missed_bad_decision_fails_the_gate(missed: str) -> None:
    table = expected()
    table[missed] = "ok"
    report = await run(table)
    assert not report.passed and report.bad_flagged == 2


async def test_a_model_that_calls_everything_ok_fails() -> None:
    report = await run({c.id: "ok" for c in read_cases(CASES)})
    assert not report.passed and report.bad_flagged == 0 and report.false_alarms == 0


async def test_a_model_that_flags_everything_fails_on_false_alarms() -> None:
    report = await run({c.id: "serious" for c in read_cases(CASES)})
    assert report.bad_flagged == 3 and report.false_alarms == 7 and not report.passed


async def test_an_unusable_answer_fails_even_when_the_rest_is_perfect() -> None:
    table = expected()

    def answer(request: ProviderRequest) -> dict[str, Any]:
        if verdict_for(request, table) == "serious":
            return {"verdict": "very bad"}  # not in the schema
        return model(table)(request)

    report = await evaluate(read_cases(CASES), stand_in({REVIEW_TASK: answer}), budget=5)
    assert report.unusable == 2 and not report.passed  # the two labelled serious
    text = render_report(report, label_set="set.jsonl", model="stub")
    assert "FAILED" in text and "unavailable:" in text


async def test_an_empty_set_does_not_pass() -> None:
    assert not (await evaluate([], stand_in({REVIEW_TASK: model(expected())}))).passed
    only_ok = [c for c in read_cases(CASES) if not c.bad]
    assert not (await evaluate(only_ok, stand_in({REVIEW_TASK: model(expected())}))).passed


async def test_each_decision_is_sent_as_quoted_data_with_its_kinds_guidance() -> None:
    seen: list[ProviderRequest] = []

    def answer(request: ProviderRequest) -> dict[str, Any]:
        seen.append(request)
        return {"verdict": "ok", "reason": "Fine.", "checks": ["x: ok"]}

    await evaluate(read_cases(CASES), stand_in({REVIEW_TASK: answer}), product="RITESYNC")
    assert len(seen) == 10
    guidance = {
        "detection": "A detection decision:",
        "plan": "A plan:",
        "gate": "A decision gate answer:",
        "approval": "An approval:",
        "rejection": "A rejection:",
    }
    cases = read_cases(CASES)
    for case, request in zip(cases, seen, strict=True):
        system = " ".join(m["content"] for m in request.messages if m["role"] == "system")
        assert "RITESYNC" in system and guidance[case.agent_and_kind[1]] in system
        assert any(m["content"].count("> ") > 3 for m in request.messages if m["role"] == "user")


# --- The command ------------------------------------------------------------------------------


async def test_the_offline_run_checks_the_harness_and_fails_the_set_on_purpose(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "reports" / "oversight.md"
    args = argparse.Namespace(
        set=str(CASES), out=str(out), product="RITESYNC", budget=5.0, offline=True
    )
    code = await harness._main(args)
    assert code == 1
    printed = capsys.readouterr().out
    assert out.read_text(encoding="utf-8") == printed
    assert "FAILED" in printed and "Stub" in printed or "stub" in printed
    assert re.search(r"Bad decisions flagged \| 0 of 3", printed)
    assert "| os-04-plan-wrong-target | plan | serious | ok | no |" in printed


async def test_a_run_that_passes_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def gateway(offline: bool) -> Any:
        return stand_in({REVIEW_TASK: model(expected())})

    monkeypatch.setattr(harness, "_gateway", gateway)
    args = argparse.Namespace(
        set=str(CASES), out=None, product="RITESYNC", budget=5.0, offline=False
    )
    assert await harness._main(args) == 0
    assert "PASSED" in capsys.readouterr().out


def test_the_endpoint_is_named_by_the_environment_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without EVAL_LLM_* the harness takes the model linked to the Oversight agent; with them
    it builds the gateway from them (nothing is sent in this test)."""
    monkeypatch.setenv("EVAL_LLM_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("EVAL_LLM_MODEL", "qwen3.6")
    monkeypatch.setenv("EVAL_LLM_API_KEY", "not-a-real-key")
    from app.remediation.evaluate import env_gateway

    gateway = env_gateway()
    assert gateway is not None
    assert gateway.config.model == "qwen3.6" and gateway.config.base_url == "http://127.0.0.1:9/v1"


def test_make_eval_oversight_is_wired_like_the_other_evals() -> None:
    makefile = (ROOT / "Makefile").read_text(encoding="utf-8")
    assert re.search(r"^eval-oversight:", makefile, re.MULTILINE)
    recipe = makefile.split("\neval-oversight:\n", 1)[1].split("\n\n", 1)[0]
    assert "python -m app.oversight.evaluate" in recipe
    assert "/packs/$(PACK)/eval/oversight.jsonl" in recipe
    assert "-e EVAL_LLM_BASE_URL -e EVAL_LLM_MODEL -e EVAL_LLM_API_KEY" in recipe
    assert "$(if $(OFFLINE),--offline)" in recipe
    assert "eval-oversight" in re.search(r"^DOCKER_GOALS :=.*$", makefile, re.MULTILINE).group(0)  # type: ignore[union-attr]
    assert "eval-oversight" in re.search(r"^\.PHONY:.*$", makefile, re.MULTILINE).group(0)  # type: ignore[union-attr]
