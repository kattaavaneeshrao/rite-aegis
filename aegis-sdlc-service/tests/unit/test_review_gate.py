"""The review gate's matching of acceptance criteria (review/gate.py).

Seen live on Qwen: the reviewer verified every criterion but echoed them without the final full stop, so the
exact-text match counted none and a clean approve became three blockers in every round.
"""

from __future__ import annotations

import pytest

from aegis_sdlc.agents.reviewer.gate import gate
from aegis_sdlc.agents.reviewer.models import CriterionCheck, FinishAction
from aegis_sdlc.agents.reviewer.prompts import criteria_of

CRITERIA = (
    "Calling sub(5, 3) returns 2 instead of 8.",
    "The add function must continue to return a + b.",
)


def review(*checks: tuple[str, str]) -> FinishAction:
    return FinishAction(
        decision="approve",
        summary="fine",
        criteria=[
            CriterionCheck(criterion=text, status=status, evidence="seen in the diff")
            for text, status in checks
        ],
    )


def decide(reply: FinishAction) -> tuple[str, list[str]]:
    blockers, advisories, decision, _, _ = gate(reply, "", expected_criteria=CRITERIA)
    return decision, [f.message for f in [*blockers, *advisories]]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (CRITERIA[0], CRITERIA[1]),
        # what the live reviewer wrote: no full stop, other case and spacing
        ("Calling sub(5, 3) returns 2 instead of 8", "the add function must continue to return a + b"),
        # by number, as the context lists them
        ("1. Calling sub(5, 3) returns 2 instead of 8.", "2"),
        ("Criterion 1: Calling sub(5, 3) returns 2 instead of 8", "#2"),
    ],
)
def test_a_verified_criterion_counts_however_it_is_echoed(first: str, second: str) -> None:
    assert decide(review((first, "VERIFIED"), (second, "VERIFIED"))) == ("approve", [])


def test_a_shortened_or_reworded_criterion_does_not_count() -> None:
    decision, messages = decide(review(("sub(5, 3) returns 2", "VERIFIED"), (CRITERIA[1], "VERIFIED")))
    assert decision == "request_changes"
    assert messages == [f"acceptance criterion not shown: {CRITERIA[0]}"]


def test_the_right_number_with_another_criterions_text_does_not_count() -> None:
    decision, messages = decide(review((f"1. {CRITERIA[1]}", "VERIFIED"), (CRITERIA[1], "VERIFIED")))
    assert decision == "request_changes" and messages == [f"acceptance criterion not shown: {CRITERIA[0]}"]


def test_missing_blocks_and_partial_is_an_advisory() -> None:
    decision, messages = decide(review((CRITERIA[0], "MISSING"), (CRITERIA[1], "PARTIAL")))
    assert decision == "request_changes"
    assert messages == [
        f"acceptance criterion not shown: {CRITERIA[0]}",
        f"acceptance criterion only partly shown: {CRITERIA[1]}",
    ]


def test_a_criterion_left_out_blocks() -> None:
    decision, messages = decide(review((CRITERIA[0], "VERIFIED")))
    assert decision == "request_changes" and messages == [f"acceptance criterion not shown: {CRITERIA[1]}"]


def test_plan_headings_are_sections_and_their_bullets_are_the_criteria() -> None:
    # the plan text as stages/planner.py `_plan_ready` writes it; seen live: the headings became "criteria"
    plan = "\n".join(
        [
            "Classification: defect",
            "Root cause: sub returns a + b",
            "Acceptance criteria:",
            "- Calling sub(5, 3) returns 2 instead of 8.",
            "- add still returns a + b.",
            "Steps:",
            "1. tiny.py: return a - b",
            "Must not change:",
            "- test_tiny.py",
        ]
    )
    assert criteria_of("Rule F19 no longer fires.", plan) == [
        "Rule F19 no longer fires.",
        "Calling sub(5, 3) returns 2 instead of 8.",
        "add still returns a + b.",
    ]


def test_an_inline_criterion_after_the_heading_is_kept() -> None:
    assert criteria_of("check", "Acceptance criteria: the job finishes") == ["check", "the job finishes"]


def test_pre_qa_criteria_are_used_one_by_one() -> None:
    note = "A long free-text note. With several requirements."
    assert criteria_of(note, "plan", ["first thing", "second thing"]) == ["first thing", "second thing"]


def test_a_note_with_three_bullet_lines_is_three_criteria() -> None:
    note = "- the total includes the last item\n* the empty list gives 0\n3. negative prices are rejected"
    assert criteria_of(note, "") == [
        "the total includes the last item",
        "the empty list gives 0",
        "negative prices are rejected",
    ]


def test_a_note_of_sentences_is_split_after_each_full_stop() -> None:
    assert criteria_of("The total is right. The empty list gives 0.", "") == [
        "The total is right.",
        "The empty list gives 0.",
    ]


def test_a_single_sentence_note_is_one_criterion() -> None:
    assert criteria_of("Rule F19 no longer fires.", "") == ["Rule F19 no longer fires."]


def test_no_note_and_no_pre_qa_gives_no_criteria() -> None:
    assert criteria_of("", "plan text") == []
    assert criteria_of("  ", "plan text", []) == []


def test_technical_checks_of_the_plan_count() -> None:
    plan = "Technical checks:\n- the migration is idempotent"
    assert criteria_of("", plan) == ["the migration is idempotent"]


def test_the_gate_approves_when_each_criterion_is_shown_and_names_only_the_missing_one() -> None:
    expected = criteria_of("- alpha holds\n- beta holds\n- gamma holds", "")
    shown = review(("alpha holds", "VERIFIED"), ("beta holds", "VERIFIED"), ("gamma holds", "VERIFIED"))
    assert gate(shown, "", expected_criteria=expected)[2] == "approve"
    partial = review(("alpha holds", "VERIFIED"), ("gamma holds", "VERIFIED"))
    blockers, _, decision, _, _ = gate(partial, "", expected_criteria=expected)
    assert decision == "request_changes"
    assert [b.message for b in blockers] == ["acceptance criterion not shown: beta holds"]
