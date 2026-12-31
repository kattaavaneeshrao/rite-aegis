"""Judging added test files per stack: jest by file path, go by package directory and test name, maven by class."""

from __future__ import annotations

import json

import pytest

from aegis_sdlc.pipeline.outcomes import Passed, TestsFailed
from aegis_sdlc.workspace.compare import compare, reproduction_status
from aegis_sdlc.workspace.detect import Stack
from aegis_sdlc.workspace.reproduction import (
    build_failed_on_added,
    declared_go_tests,
    go_test_names,
)
from aegis_sdlc.workspace.results import TestResults, parse_go_json, parse_junit


def jest_junit(file: str, name: str, *, failed: bool = False) -> str:
    """What jest-junit writes with JEST_JUNIT_SUITE_NAME and JEST_JUNIT_CLASSNAME set to `{filepath}`."""
    body = "<failure message='boom'/>" if failed else ""
    return (
        f"<testsuites name='jest tests'><testsuite name='{file}'>"
        f"<testcase classname='{file}' name='{name}'>{body}</testcase></testsuite></testsuites>"
    )


def go_events(*events: tuple[str, str, str | None]) -> str:
    return "\n".join(
        json.dumps({"Action": action, "Package": package, **({"Test": test} if test else {})})
        for action, package, test in events
    )


class FakeFiles:
    def __init__(self, files: dict[str, str]) -> None:
        self.files = files

    async def read(self, path: str) -> str | None:
        return self.files.get(path)

    async def list(self, path: str) -> list[str]:
        return []


# --- jest -------------------------------------------------------------------------------------


@pytest.mark.parametrize("added", ["mul.test.js", "./mul.test.js", "src/mul.test.js"])
def test_jest_result_is_mapped_to_the_added_file_by_its_path(added: str) -> None:
    path = added.removeprefix("./")
    work = parse_junit([jest_junit(path, "mul")])
    assert reproduction_status(work, [added]) == {added: "passing"}


def test_jest_failure_in_the_added_file_is_red_and_does_not_hit_other_files() -> None:
    base = parse_junit([jest_junit("mul.test.js", "mul", failed=True), jest_junit("tiny.test.js", "sums")])
    assert reproduction_status(base, ["mul.test.js"]) == {"mul.test.js": "failing"}
    assert reproduction_status(base, ["tiny.test.js"]) == {"tiny.test.js": "passing"}


def test_jest_file_missing_from_results_is_missing() -> None:
    work = parse_junit([jest_junit("tiny.test.js", "sums")])
    assert reproduction_status(work, ["mul.test.js"]) == {"mul.test.js": "missing"}


def test_jest_added_test_passes_on_work_and_is_not_a_weakening() -> None:
    base = parse_junit([jest_junit("tiny.test.js", "sums")])
    work = TestResults(tests={**base.tests, "mul.test.js::mul": "passed"})
    assert isinstance(compare(base, work, ["mul.test.js"], "junit"), Passed)


# --- go ---------------------------------------------------------------------------------------


def test_go_test_names_are_those_go_test_runs() -> None:
    source = (
        "package tiny\n\nfunc TestMul(t *testing.T) {}\nfunc TestMain(m *testing.M) {}\n"
        "func Testing(t *testing.T) {}\nfunc Test_under(t *testing.T) {}\n"
        "func BenchmarkMul(b *testing.B) {}\nfunc ExampleMul() {}\nfunc helper() {}\n"
        "func (s *S) TestMethod() {}\n"
    )
    assert go_test_names(source) == {"TestMul", "Test_under", "ExampleMul"}


async def test_declared_go_tests_reads_only_go_files() -> None:
    files = FakeFiles({"a/mul_test.go": "func TestMul(t *testing.T) {}\n", "helper_test.go": "func h() {}\n"})
    declared = await declared_go_tests(files, ["a/mul_test.go", "helper_test.go", "x.js", "gone_test.go"])
    assert declared == {
        "a/mul_test.go": frozenset({"TestMul"}),
        "helper_test.go": frozenset(),
        "gone_test.go": frozenset(),
    }


GO_WORK = parse_go_json(
    go_events(
        ("pass", "example.com/tiny", "TestMul"),
        ("pass", "example.com/tiny", "TestSum"),
        ("pass", "example.com/tiny/sub", "TestMul"),
        ("pass", "example.com/tiny/sub", "TestMul/case"),
        ("fail", "example.com/tiny/other", "TestOther"),
    )
)


def test_go_file_is_mapped_by_package_directory_and_test_name() -> None:
    declared = {"mul_test.go": frozenset({"TestMul"}), "sub/mul_test.go": frozenset({"TestMul"})}
    status = reproduction_status(GO_WORK, ["mul_test.go", "sub/mul_test.go"], declared)
    assert status == {"mul_test.go": "passing", "sub/mul_test.go": "passing"}


def test_go_file_in_a_directory_ignores_the_same_test_name_elsewhere() -> None:
    declared = {"other/mul_test.go": frozenset({"TestMul"})}
    assert reproduction_status(GO_WORK, ["other/mul_test.go"], declared) == {"other/mul_test.go": "missing"}


def test_go_subtests_count_for_their_parent_and_a_failing_one_is_red() -> None:
    work = parse_go_json(
        go_events(("pass", "m/p", "TestMul"), ("fail", "m/p", "TestMul/case"), ("fail", "m/p", None))
    )
    declared = {"p/mul_test.go": frozenset({"TestMul"})}
    assert reproduction_status(work, ["p/mul_test.go"], declared) == {"p/mul_test.go": "failing"}


def test_go_compare_judges_the_added_file_against_work_results() -> None:
    declared = {"mul_test.go": frozenset({"TestMul"})}
    base = parse_go_json(go_events(("pass", "m", "TestSum")))
    work = parse_go_json(go_events(("pass", "m", "TestSum"), ("pass", "m", "TestMul")))
    assert isinstance(compare(base, work, ["mul_test.go"], "go-json", declared=declared), Passed)
    failing = parse_go_json(go_events(("pass", "m", "TestSum"), ("fail", "m", "TestMul")))
    verdict = compare(base, failing, ["mul_test.go"], "go-json", declared=declared)
    assert isinstance(verdict, TestsFailed) and "mul_test.go" in verdict.new_failures


def test_go_without_declared_names_does_not_map_the_file() -> None:
    assert reproduction_status(GO_WORK, ["mul_test.go"]) == {"mul_test.go": "missing"}


def test_go_build_failure_is_a_collection_error() -> None:
    assert parse_go_json(go_events(("fail", "m", None))).collection_error


# --- maven and gradle -------------------------------------------------------------------------

SUREFIRE = (
    "<testsuite name='dev.aegis.MulTest'><testcase classname='dev.aegis.MulTest' name='mul'/></testsuite>"
)
MVN_ERROR = (
    "[ERROR] COMPILATION ERROR :\n"
    "[ERROR] /src/src/test/java/dev/aegis/MulTest.java:[9,35] cannot find symbol\n"
    "[ERROR]   symbol:   method mul(int,int)\n"
    "[ERROR] Failed to execute goal maven-compiler-plugin:3.11.0:testCompile (default-testCompile)\n"
)
MULTEST = "src/test/java/dev/aegis/MulTest.java"


def test_surefire_class_is_mapped_to_the_added_java_file() -> None:
    work = parse_junit([SUREFIRE])
    assert reproduction_status(work, [MULTEST]) == {MULTEST: "passing"}


def test_surefire_nested_classes_belong_to_the_outer_file() -> None:
    nested = (
        "<testsuite name='n'><testcase classname='dev.aegis.MulTest$Inner' name='x'><failure/></testcase>"
        "</testsuite>"
    )
    assert reproduction_status(parse_junit([nested]), [MULTEST]) == {MULTEST: "failing"}


def test_maven_compile_error_in_the_added_test_is_red() -> None:
    assert build_failed_on_added("maven", MVN_ERROR, 1, [MULTEST], base_builds=True)
    # the errors name the file, so a base that is not known to build does not change that
    assert build_failed_on_added("maven", MVN_ERROR, 1, [MULTEST], base_builds=False)


def test_maven_compile_error_in_other_code_is_not_red() -> None:
    output = MVN_ERROR.replace("src/test/java/dev/aegis/MulTest.java", "src/main/java/dev/aegis/Tiny.java")
    assert not build_failed_on_added("maven", output, 1, [MULTEST], base_builds=True)


def test_maven_compile_errors_in_the_added_file_and_in_other_code_are_not_red() -> None:
    output = MVN_ERROR + "[ERROR] /src/src/main/java/dev/aegis/Tiny.java:[3,1] class, interface expected\n"
    assert not build_failed_on_added("maven", output, 1, [MULTEST], base_builds=True)


def test_a_build_failure_that_is_not_a_compile_error_is_not_red() -> None:
    output = "[ERROR] Failed to execute goal on project tiny: Could not resolve dependencies\n"
    assert not build_failed_on_added("maven", output, 1, [MULTEST], base_builds=True)


def test_compile_error_without_a_named_file_needs_a_base_that_builds() -> None:
    output = "[ERROR] COMPILATION ERROR :\n[ERROR] Failed to execute goal maven-compiler-plugin\n"
    assert build_failed_on_added("maven", output, 1, [MULTEST], base_builds=True)
    assert not build_failed_on_added("maven", output, 1, [MULTEST], base_builds=False)


def test_a_passing_or_unknown_exit_status_is_not_red() -> None:
    assert not build_failed_on_added("maven", MVN_ERROR, 0, [MULTEST], base_builds=True)
    assert not build_failed_on_added("maven", MVN_ERROR, None, [MULTEST], base_builds=True)


def test_gradle_compile_errors_are_judged_like_maven() -> None:
    ours = (
        "> Task :compileTestJava FAILED\n"
        "/src/src/test/java/dev/aegis/MulTest.java:9: error: cannot find symbol\n"
        "* What went wrong:\nExecution failed for task ':compileTestJava'.\n"
    )
    assert build_failed_on_added("gradle", ours, 1, [MULTEST], base_builds=True)
    theirs = ours.replace("src/test/java/dev/aegis/MulTest.java", "src/main/java/dev/aegis/Tiny.java")
    assert not build_failed_on_added("gradle", theirs, 1, [MULTEST], base_builds=True)


def test_gradle_kotlin_errors_are_read() -> None:
    added = "src/test/kotlin/MulTest.kt"
    output = (
        "Execution failed for task ':compileTestKotlin'.\n"
        "e: file:///src/src/test/kotlin/MulTest.kt:4:9 Unresolved reference: mul\n"
    )
    assert build_failed_on_added("gradle", output, 1, [added], base_builds=True)


@pytest.mark.parametrize("stack", ["python", "node", "go", "custom"])
def test_other_stacks_are_not_judged_by_their_output(stack: Stack) -> None:
    assert not build_failed_on_added(stack, MVN_ERROR, 1, [MULTEST], base_builds=True)
