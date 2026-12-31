"""Judge a work run against its base run: new failures, reproduction tests, and runs that never got going."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Literal

from aegis_sdlc.pipeline.outcomes import CannotRun, Passed, TestsFailed
from aegis_sdlc.workspace.detect import ResultFormat
from aegis_sdlc.workspace.results import SUITE_ID, TestResults

type Verdict = Passed | TestsFailed | CannotRun
type _Breakage = Literal["install", "collection", "timeout", "results"]

MAX_LISTED = 500
"""Failing ids carried in a verdict; the summary says how many more there were."""

_MARKERS: dict[_Breakage, str] = {
    "install": "(install)",
    "collection": "(collection)",
    "timeout": "(timeout)",
    "results": "(results)",
}
_REASONS: dict[_Breakage, str] = {
    "install": "installing the dependencies failed",
    "collection": "the tests could not be collected or built",
    "timeout": "the run timed out",
    "results": "the run produced no test results",
}
_ASK = "Which install and test commands (and image) should be used? Answer with all three."


def _breakage(results: TestResults, install_failed: bool, result_format: ResultFormat) -> _Breakage | None:
    if install_failed:
        return "install"
    if results.collection_error:
        return "collection"
    if results.timed_out:
        return "timeout"
    if not results.tests and result_format != "exit-code":
        return "results"
    return None


_SOURCE_EXT = re.compile(r"\.(?:py|java|kt|js|jsx|ts|tsx|go)$")

type Declared = Mapping[str, frozenset[str]]
"""Test names a test file declares, by file path. Only `go test` needs it: it reports packages and test
function names, never files."""


def _module(entry: str) -> str:
    return _SOURCE_EXT.sub("", entry).replace("\\", "/").replace("/", ".")


def _norm(path: str) -> str:
    path = path.replace("\\", "/")
    return path[2:] if path.startswith("./") else path


def _go_matches(entry: str, names: frozenset[str], test_id: str) -> bool:
    """A result of a Go test the file declares, in the package of the file's directory."""
    package, _, test = test_id.partition("::")
    if test.partition("/")[0] not in names:
        return False
    directory = _norm(entry).rpartition("/")[0]
    # the package is an import path ending in the directory; the root directory is the module itself
    return not directory or package == directory or package.endswith(f"/{directory}")


def _matches(entry: str, test_id: str, declared: Declared | None = None) -> bool:
    """Does a reproduction entry (a test id, a suite, or a test file path) name this result id?"""
    if declared is not None and entry in declared:
        return _go_matches(entry, declared[entry], test_id)
    suite = test_id.partition("::")[0]
    if entry in (test_id, suite) or test_id.startswith(f"{entry}::"):
        return True
    # jest and vitest report the file path as the suite; Java reports nested classes as `Outer$Inner`
    entry_path, suite_path = _norm(entry), _norm(suite.partition("$")[0])
    if entry_path == suite_path:
        return True
    module = _module(entry_path)
    return (
        suite_path == module
        or suite_path.startswith(f"{module}.")
        or module.endswith(f".{suite_path}")
        or suite_path.endswith(f".{module}")
    )


def _reproduction_failures(
    work: TestResults, reproduction_tests: Sequence[str], declared: Declared | None = None
) -> list[str]:
    """Entries that did not pass: a test that failed, or that no result mentions at all."""
    failed: list[str] = []
    for entry in reproduction_tests:
        statuses = [s for i, s in work.tests.items() if _matches(entry, i, declared)]
        if not statuses or any(s != "passed" for s in statuses):
            failed.append(entry)
    return failed


def reproduction_status(
    work: TestResults, reproduction_tests: Sequence[str], declared: Declared | None = None
) -> dict[str, Literal["failing", "passing", "missing"]]:
    """For each reproduction entry: failing (a matching result failed or errored), passing, or missing (no result).

    Args:
        work: The results to look in.
        reproduction_tests: Test ids, suites or test file paths.
        declared: The test names each Go test file declares (see `Declared`); a path in it is matched by
            package directory and test name instead of by module name.
    """
    out: dict[str, Literal["failing", "passing", "missing"]] = {}
    for entry in reproduction_tests:
        statuses = [s for i, s in work.tests.items() if _matches(entry, i, declared)]
        if not statuses:
            out[entry] = "missing"
        elif any(s in ("failed", "error") for s in statuses):
            out[entry] = "failing"
        elif not any(s == "passed" for s in statuses):
            out[entry] = "missing"  # only skipped
        else:
            out[entry] = "passing"
    return out


def _listed(ids: Sequence[str]) -> tuple[list[str], str]:
    shown = list(ids[:MAX_LISTED])
    more = len(ids) - len(shown)
    return shown, f" (and {more} more)" if more else ""


def _counts(results: TestResults) -> str:
    by_status = {
        s: sum(1 for v in results.tests.values() if v == s) for s in ("passed", "failed", "error", "skipped")
    }
    shown = ", ".join(f"{n} {s}" for s, n in by_status.items() if n)
    return f"{len(results.tests)} tests ({shown})" if shown else "no tests"


def _reproduction_ids(
    results: TestResults, reproduction_tests: Sequence[str], declared: Declared | None
) -> frozenset[str]:
    return frozenset(
        i for i in results.tests if any(_matches(entry, i, declared) for entry in reproduction_tests)
    )


def _weakened(
    base: TestResults, work: TestResults, reproduction_tests: Sequence[str], declared: Declared | None
) -> list[str]:
    """Ids that passed on base and are skipped, errored or missing on work (a failure is an ordinary new failure)."""
    own = _reproduction_ids(base, reproduction_tests, declared)
    return sorted(
        i
        for i, status in base.tests.items()
        if status == "passed" and i not in own and work.tests.get(i, "missing") not in ("passed", "failed")
    )


def _fewer_results(
    base: TestResults, work: TestResults, reproduction_tests: Sequence[str], declared: Declared | None
) -> tuple[int, int] | None:
    """Base and work counts when work reports fewer tests; the reproduction tests only exist on work."""
    base_count = len(base.tests) - len(_reproduction_ids(base, reproduction_tests, declared))
    work_count = len(work.tests) - len(_reproduction_ids(work, reproduction_tests, declared))
    return (base_count, work_count) if work_count < base_count else None


def compare(
    base: TestResults,
    work: TestResults,
    reproduction_tests: Sequence[str],
    result_format: ResultFormat,
    install_failed: bool = False,
    *,
    base_install_failed: bool = False,
    declared: Declared | None = None,
) -> Verdict:
    """Decide the tester outcome from the work run and the base run.

    `new_failures = failing(work) - failing(base)`, and the reproduction tests must pass on `work`.
    A run that never got going (install failed, collection error, timeout, no results) is
    `tests_failed` with the cause in the summary, because the Coder can fix a build it broke, unless
    base fails the same way: then the question goes to the approver. For `exit-code` the whole
    suite is one pseudo-test, so work red with base red cannot be told apart from new failures.

    The behavioural check (cause `tests_weakened`, named at the start of the summary) catches what
    no static rule sees: every test that passed on base must still be reported as passed on work,
    so skipped, xfailed, errored or missing tests fail the run, and so does a work run that reports
    fewer tests than base (for example one that exits 0 early).

    Args:
        base: Results of the untouched code.
        work: Results of the changed code.
        reproduction_tests: Test ids, suites or file paths QA wrote; each must pass on `work`. A
            path matches results whose suite is the file's module name. An entry that no result
            mentions counts as not passing. They do not exist on base, so the base comparison
            leaves them out.
        result_format: The plan's format; `exit-code` has no per-test results.
        install_failed: The install step of the work run failed.
        base_install_failed: The install step of the base run failed.
        declared: The test names each Go test file declares, for `go test` (see `reproduction_status`).
    """
    work_breakage = _breakage(work, install_failed, result_format)
    base_breakage = _breakage(base, base_install_failed, result_format)
    if work_breakage is not None:
        if work_breakage == base_breakage:
            return CannotRun(
                question=f"The tests cannot run on the original code either: {_REASONS[work_breakage]}. {_ASK}"
            )
        return TestsFailed(
            new_failures=[_MARKERS[work_breakage]],
            summary=f"The tests did not run: {_REASONS[work_breakage]}.",
        )

    work_failing = work.failing
    base_failing = base.failing if base_breakage is None else frozenset[str]()
    if result_format == "exit-code" and SUITE_ID in work_failing and SUITE_ID in base_failing:
        return CannotRun(
            question="The test command fails both with and without the change, and it reports only an exit "
            f"status, so new failures cannot be told from old ones. {_ASK}"
        )
    new_failures = sorted(work_failing - base_failing)
    comparable = result_format != "exit-code"
    reproduction = _reproduction_failures(work, reproduction_tests, declared) if comparable else []
    weakened = (
        _weakened(base, work, reproduction_tests, declared) if comparable and base_breakage is None else []
    )
    fewer = (
        _fewer_results(base, work, reproduction_tests, declared)
        if comparable and base_breakage is None
        else None
    )
    if new_failures or reproduction or weakened or fewer:
        listed = new_failures + [r for r in (*reproduction, *weakened) if r not in new_failures]
        failures, more = _listed(listed)
        parts = []
        if weakened:
            names = ", ".join(weakened[:10])
            parts.append(
                f"tests_weakened: {len(weakened)} test(s) passed on the original code but are skipped, "
                f"errored or missing now: {names}"
            )
        if fewer:
            parts.append(
                f"tests_weakened: the run reports {fewer[1]} tests where the original code has {fewer[0]}"
            )
        if new_failures:
            parts.append(f"{len(new_failures)} new failing test(s)")
        if reproduction:
            parts.append(
                f"{len(reproduction)} reproduction test(s) not passing: {', '.join(reproduction[:10])}"
            )
        return TestsFailed(
            new_failures=failures or [SUITE_ID], summary=f"{'; '.join(parts)}{more}. Run: {_counts(work)}."
        )
    if work_failing:
        return Passed(
            summary=f"No new failures: {len(work_failing)} test(s) fail on the original code too. "
            f"Run: {_counts(work)}."
        )
    return Passed(summary=f"All green: {_counts(work)}.")
