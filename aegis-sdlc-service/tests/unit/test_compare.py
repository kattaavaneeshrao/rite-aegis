from __future__ import annotations

import pytest

from aegis_sdlc.pipeline.outcomes import CannotRun, Passed, TestsFailed
from aegis_sdlc.workspace import compare as compare_module
from aegis_sdlc.workspace.compare import compare
from aegis_sdlc.workspace.results import TestResults, TestStatus, exit_code_results


def res(statuses: dict[str, TestStatus] | None = None, **flags: bool) -> TestResults:
    return TestResults(tests=statuses or {}, **flags)


GREEN = res({"s::a": "passed", "s::b": "passed"})
RED_B = res({"s::a": "passed", "s::b": "failed"})


def test_work_green_passes() -> None:
    verdict = compare(GREEN, GREEN, [], "junit")
    assert isinstance(verdict, Passed)
    assert "All green" in verdict.summary and "2 passed" in verdict.summary


def test_only_failures_that_also_fail_on_base_pass() -> None:
    verdict = compare(RED_B, RED_B, [], "junit")
    assert isinstance(verdict, Passed)
    assert "1 test(s) fail on the original code too" in verdict.summary


def test_a_new_failure_fails() -> None:
    work = res({"s::a": "error", "s::b": "failed", "s::c": "passed"})
    verdict = compare(RED_B, work, [], "junit")
    assert isinstance(verdict, TestsFailed)
    assert verdict.new_failures == ["s::a"]
    assert "1 new failing" in verdict.summary


def test_a_failure_that_base_does_not_have_is_new() -> None:
    verdict = compare(GREEN, RED_B, [], "junit")
    assert isinstance(verdict, TestsFailed) and verdict.new_failures == ["s::b"]


def test_a_fixed_base_failure_is_not_a_failure() -> None:
    assert isinstance(compare(RED_B, GREEN, [], "junit"), Passed)


@pytest.mark.parametrize("entry", ["s::a", "s", "s/a.py", "tests/s.py", "src/test/java/s.java", "s.a"])
def test_reproduction_entries_match_ids_suites_and_paths(entry: str) -> None:
    statuses: dict[str, TestStatus] = {
        "tests.s::t1": "passed",
        "pkg.s::t2": "passed",
        "s::a": "passed",
        "s.a::t": "passed",
    }
    work = res({**statuses, "base::t": "passed"})
    assert isinstance(compare(res({"base::t": "passed"}), work, [entry], "junit"), Passed)


def test_reproduction_test_still_failing_fails_even_if_base_fails_too() -> None:
    work = res({"tests.test_x::test_repro": "failed", "s::a": "passed"})
    verdict = compare(work, work, ["tests/test_x.py"], "junit")
    assert isinstance(verdict, TestsFailed)
    assert verdict.new_failures == ["tests/test_x.py"]
    assert "reproduction" in verdict.summary


def test_reproduction_test_missing_from_results_counts_as_not_passing() -> None:
    verdict = compare(GREEN, GREEN, ["tests/test_gone.py"], "junit")
    assert isinstance(verdict, TestsFailed) and verdict.new_failures == ["tests/test_gone.py"]


def test_reproduction_and_new_failure_are_both_listed_once() -> None:
    work = res({"tests.test_x::t": "failed", "o::k": "passed"})
    verdict = compare(res({"o::k": "passed"}), work, ["tests.test_x::t", "tests/test_y.py"], "junit")
    assert isinstance(verdict, TestsFailed)
    assert verdict.new_failures == ["tests.test_x::t", "tests/test_y.py"]


def test_a_skipped_reproduction_test_is_not_a_pass() -> None:
    work = res({"tests.test_x::t": "skipped", "s::a": "passed"})
    assert isinstance(compare(res({"s::a": "passed"}), work, ["tests/test_x.py"], "junit"), TestsFailed)


@pytest.mark.parametrize(
    ("work", "install_failed", "marker", "words"),
    [
        (res(), True, "(install)", "installing"),
        (res({"s::a": "error"}, collection_error=True), False, "(collection)", "collected"),
        (res({"s::a": "passed"}, timed_out=True), False, "(timeout)", "timed out"),
        (res(), False, "(results)", "no test results"),
    ],
)
def test_work_that_never_got_going_is_tests_failed_when_base_ran_fine(
    work: TestResults, install_failed: bool, marker: str, words: str
) -> None:
    verdict = compare(GREEN, work, [], "junit", install_failed)
    assert isinstance(verdict, TestsFailed)
    assert verdict.new_failures == [marker]
    assert words in verdict.summary


@pytest.mark.parametrize(
    ("base", "work", "install_failed", "base_install_failed"),
    [
        (res(), res(), True, True),
        (res(collection_error=True), res(collection_error=True), False, False),
        (res({"s::a": "passed"}, timed_out=True), res({"s::a": "passed"}, timed_out=True), False, False),
        (res(), res(), False, False),
    ],
)
def test_same_breakage_on_base_is_a_question(
    base: TestResults, work: TestResults, install_failed: bool, base_install_failed: bool
) -> None:
    verdict = compare(base, work, [], "junit", install_failed, base_install_failed=base_install_failed)
    assert isinstance(verdict, CannotRun)
    assert "original code" in verdict.question


def test_a_different_breakage_on_base_is_still_tests_failed() -> None:
    verdict = compare(res(collection_error=True), res({"s::a": "passed"}, timed_out=True), [], "junit")
    assert isinstance(verdict, TestsFailed) and verdict.new_failures == ["(timeout)"]


def test_a_broken_base_gives_no_failures_to_subtract() -> None:
    verdict = compare(res(collection_error=True), RED_B, [], "junit")
    assert isinstance(verdict, TestsFailed) and verdict.new_failures == ["s::b"]


def test_exit_code_work_red_base_green_is_the_suite() -> None:
    verdict = compare(exit_code_results(0), exit_code_results(1), ["ignored"], "exit-code")
    assert isinstance(verdict, TestsFailed) and verdict.new_failures == ["(suite)"]


def test_exit_code_work_red_base_green_again() -> None:
    verdict = compare(exit_code_results(0), exit_code_results(2), [], "exit-code")
    assert isinstance(verdict, TestsFailed) and verdict.new_failures == ["(suite)"]


def test_exit_code_both_red_is_a_question() -> None:
    verdict = compare(exit_code_results(1), exit_code_results(1), [], "exit-code")
    assert isinstance(verdict, CannotRun)
    assert "exit status" in verdict.question


def test_exit_code_green_passes_and_reproduction_tests_are_not_checkable() -> None:
    verdict = compare(exit_code_results(0), exit_code_results(0), ["tests/test_x.py"], "exit-code")
    assert isinstance(verdict, Passed)


def test_exit_code_timeout_is_a_timeout() -> None:
    verdict = compare(exit_code_results(0), exit_code_results(None, timed_out=True), [], "exit-code")
    assert isinstance(verdict, TestsFailed) and verdict.new_failures == ["(timeout)"]


def test_no_tests_at_all_in_a_summary() -> None:
    verdict = compare(res({"s::a": "skipped"}), res({"s::a": "skipped"}), [], "junit")
    assert isinstance(verdict, Passed) and "1 skipped" in verdict.summary


def test_failing_ids_are_capped_and_the_summary_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(compare_module, "MAX_LISTED", 2)
    work = res({f"s::t{i}": "failed" for i in range(5)})
    verdict = compare(res({f"s::t{i}": "passed" for i in range(5)}), work, [], "junit")
    assert isinstance(verdict, TestsFailed)
    assert verdict.new_failures == ["s::t0", "s::t1"]
    assert "(and 3 more)" in verdict.summary


# ---- the behavioural check ---------------------------------------------------------------------

BASE = res({"s::a": "passed", "s::b": "passed", "s::c": "passed"})


@pytest.mark.parametrize("status", ["skipped", "error"])
def test_a_test_that_passed_on_base_and_is_not_passed_now_is_weakened(status: TestStatus) -> None:
    work = res({"s::a": "passed", "s::b": status, "s::c": "passed"})
    verdict = compare(BASE, work, [], "junit")
    assert isinstance(verdict, TestsFailed)
    assert verdict.new_failures == ["s::b"]
    assert verdict.summary.startswith("tests_weakened:") and "s::b" in verdict.summary


def test_a_test_missing_from_work_is_weakened_and_named() -> None:
    work = res({"s::a": "passed", "s::c": "passed", "s::d": "passed"})
    verdict = compare(BASE, work, [], "junit")
    assert isinstance(verdict, TestsFailed)
    assert verdict.new_failures == ["s::b"]
    assert "tests_weakened" in verdict.summary and "s::b" in verdict.summary


def test_fewer_results_than_base_fail_even_when_every_known_id_passes() -> None:
    # parametrised ids renamed: nothing failed, yet the count dropped
    work = res({"s::a": "passed", "s::b": "passed", "s::c": "passed"})
    base = res({**work.tests, "s::d": "failed"})
    verdict = compare(base, work, [], "junit")
    assert isinstance(verdict, TestsFailed)
    assert "reports 3 tests where the original code has 4" in verdict.summary
    assert verdict.new_failures == ["(suite)"]


def test_a_work_run_that_exits_early_with_fewer_results_fails() -> None:
    verdict = compare(BASE, res({"s::a": "passed"}), [], "junit")
    assert isinstance(verdict, TestsFailed)
    assert verdict.new_failures == ["s::b", "s::c"]
    assert "reports 1 tests where the original code has 3" in verdict.summary


def test_reproduction_tests_do_not_count_against_base_and_may_add_results() -> None:
    work = res({**BASE.tests, "tests.test_repro::test_bug": "passed"})
    assert isinstance(compare(BASE, work, ["tests/test_repro.py"], "junit"), Passed)


def test_extra_reproduction_results_cannot_hide_a_missing_base_test() -> None:
    work = res(
        {
            "s::a": "passed",
            "s::b": "passed",
            "tests.test_repro::t1": "passed",
            "tests.test_repro::t2": "passed",
        }
    )
    verdict = compare(BASE, work, ["tests/test_repro.py"], "junit")
    assert isinstance(verdict, TestsFailed) and verdict.new_failures == ["s::c"]
    assert "reports 2 tests where the original code has 3" in verdict.summary


def test_a_failing_base_test_that_is_missing_on_work_is_not_weakened() -> None:
    base = res({"s::a": "passed", "s::b": "failed"})
    work = res({"s::a": "passed", "s::z": "passed"})
    assert isinstance(compare(base, work, [], "junit"), Passed)


def test_a_broken_base_has_nothing_to_weaken() -> None:
    assert isinstance(compare(res(collection_error=True), BASE, [], "junit"), Passed)


def test_more_tests_than_base_is_fine() -> None:
    work = res({**BASE.tests, "s::new": "passed"})
    assert isinstance(compare(BASE, work, [], "junit"), Passed)


def test_a_new_failure_and_a_weakened_test_are_both_reported() -> None:
    work = res({"s::a": "failed", "s::b": "skipped", "s::c": "passed"})
    verdict = compare(BASE, work, [], "junit")
    assert isinstance(verdict, TestsFailed)
    assert verdict.new_failures == ["s::a", "s::b"]
    assert "tests_weakened" in verdict.summary and "1 new failing" in verdict.summary
