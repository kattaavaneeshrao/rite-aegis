from __future__ import annotations

import json

import pytest

from aegis_sdlc.workspace import results
from aegis_sdlc.workspace.results import (
    SUITE_ID,
    exit_code_results,
    parse_go_json,
    parse_junit,
)

PYTEST = """<?xml version="1.0" encoding="utf-8"?>
<testsuites name="pytest tests"><testsuite name="pytest" errors="0" failures="1" tests="4">
<testcase classname="test_tiny" name="test_add" time="0.001"/>
<testcase classname="test_tiny" name="test_sub"><failure message="assert 8 == 2">trace</failure></testcase>
<testcase classname="tests.test_x.TestK" name="test_skip"><skipped type="pytest.skip" message="s"/></testcase>
<testcase classname="test_tiny" name="test_err"><error message="boom">trace</error></testcase>
</testsuite></testsuites>"""

SUREFIRE = """<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="dev.aegis.TinyTest" tests="2" errors="0" skipped="0" failures="1">
<testcase name="add" classname="dev.aegis.TinyTest" time="0.01"/>
<testcase name="sub" classname="dev.aegis.TinyTest" time="0.01"><failure message="expected: &lt;2&gt;" type="org.opentest4j.AssertionFailedError">x</failure></testcase>
</testsuite>"""

GRADLE = """<testsuite name="com.x.FooTest" tests="1"><testcase name="works()" classname="com.x.FooTest"/></testsuite>"""

JEST = """<testsuites name="jest tests"><testsuite name="add" tests="1">
<testcase classname="add works" name="add works" time="0.001"/></testsuite>
<testsuite name="sub" tests="1"><testcase name="sub works"><failure>f</failure></testcase></testsuite></testsuites>"""


def test_pytest_flavour() -> None:
    parsed = parse_junit([PYTEST])
    assert parsed.tests == {
        "test_tiny::test_add": "passed",
        "test_tiny::test_sub": "failed",
        "tests.test_x.TestK::test_skip": "skipped",
        "test_tiny::test_err": "error",
    }
    assert parsed.failing == {"test_tiny::test_sub", "test_tiny::test_err"}
    assert not parsed.collection_error and not parsed.timed_out and parsed.unreadable == 0


def test_surefire_flavour() -> None:
    parsed = parse_junit([SUREFIRE.encode()])
    assert parsed.tests == {"dev.aegis.TinyTest::add": "passed", "dev.aegis.TinyTest::sub": "failed"}


def test_gradle_and_multiple_documents_merge() -> None:
    parsed = parse_junit([GRADLE, SUREFIRE])
    assert set(parsed.tests) == {
        "com.x.FooTest::works()",
        "dev.aegis.TinyTest::add",
        "dev.aegis.TinyTest::sub",
    }


def test_jest_junit_flavour_uses_the_suite_name_when_classname_is_missing() -> None:
    parsed = parse_junit([JEST])
    assert parsed.tests == {"add works::add works": "passed", "sub::sub works": "failed"}


def test_worse_status_wins_for_a_repeated_id() -> None:
    doc = '<testsuite name="s"><testcase name="t"/><testcase name="t"><failure/></testcase><testcase name="t"/></testsuite>'
    assert parse_junit([doc]).tests == {"s::t": "failed"}
    skipped_then_passed = (
        '<testsuite name="s"><testcase name="t"><skipped/></testcase><testcase name="t"/></testsuite>'
    )
    assert parse_junit([skipped_then_passed]).tests == {"s::t": "passed"}


def test_pytest_collection_failure_is_a_collection_error() -> None:
    doc = '<testsuites><testsuite name="pytest"><testcase classname="" name="tests.test_x"><error message="collection failure">t</error></testcase></testsuite></testsuites>'
    parsed = parse_junit([doc])
    assert parsed.collection_error
    assert parsed.failing == {"pytest::tests.test_x"}


def test_jest_suite_that_failed_to_run_is_a_collection_error() -> None:
    doc = '<testsuites><testsuite name="x"><testcase classname="Test suite failed to run" name="Test suite failed to run"><failure>f</failure></testcase></testsuite></testsuites>'
    assert parse_junit([doc]).collection_error


def test_timed_out_flag_is_carried() -> None:
    assert parse_junit([], timed_out=True).timed_out


def test_malformed_documents_are_counted_not_raised() -> None:
    parsed = parse_junit(["<testsuite><testcase", "", "<html/>", b"\xff\xfe\x00", SUREFIRE])
    assert parsed.unreadable == 4
    assert len(parsed.tests) == 2


def test_entity_bomb_and_external_entities_are_refused() -> None:
    bomb = (
        '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">'
        '<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;&b;&b;">]><testsuite name="&c;"><testcase name="t"/></testsuite>'
    )
    xxe = (
        '<?xml version="1.0"?><!DOCTYPE d [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        '<testsuite name="s"><testcase name="&x;"/></testsuite>'
    )
    parsed = parse_junit([bomb, xxe])
    assert parsed.tests == {}
    assert parsed.unreadable == 2


def test_oversized_document_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(results, "MAX_DOCUMENT_BYTES", 100)
    parsed = parse_junit([SUREFIRE])
    assert (parsed.tests, parsed.unreadable) == ({}, 1)


def test_test_count_and_id_length_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(results, "MAX_TESTS", 3)
    cases = "".join(f'<testcase name="t{i}"/>' for i in range(10))
    assert len(parse_junit([f'<testsuite name="s">{cases}</testsuite>']).tests) == 3
    long_name = "n" * 2000
    (only,) = parse_junit([f'<testsuite name="s"><testcase name="{long_name}"/></testsuite>']).tests
    assert len(only) == results.MAX_ID_CHARS


def go_lines(*events: dict[str, str]) -> str:
    return "\n".join(json.dumps(e) for e in events)


def test_go_json_statuses() -> None:
    out = go_lines(
        {"Action": "run", "Package": "p", "Test": "TestA"},
        {"Action": "output", "Package": "p", "Test": "TestA", "Output": "x"},
        {"Action": "pass", "Package": "p", "Test": "TestA"},
        {"Action": "fail", "Package": "p", "Test": "TestB"},
        {"Action": "skip", "Package": "p", "Test": "TestC"},
        {"Action": "fail", "Package": "p"},
    )
    parsed = parse_go_json(out)
    assert parsed.tests == {"p::TestA": "passed", "p::TestB": "failed", "p::TestC": "skipped"}
    assert not parsed.collection_error


def test_go_build_failure_is_a_collection_error() -> None:
    out = "# p\nsyntax error\n" + go_lines(
        {"Action": "output", "Package": "p"}, {"Action": "fail", "Package": "p"}
    )
    parsed = parse_go_json(out.encode())
    assert parsed.tests == {} and parsed.collection_error
    assert parse_go_json(go_lines({"Action": "build-fail", "Package": "p"})).collection_error


def test_go_ignores_garbage_and_oversized_lines() -> None:
    huge = '{"Action": "fail", "Test": "T", "Package": "p", "Output": "' + "x" * 70_000 + '"}'
    out = "\n".join(
        ["not json", "{broken", "[1]", huge, go_lines({"Action": "pass", "Package": "p", "Test": "T"})]
    )
    assert parse_go_json(out).tests == {"p::T": "passed"}


def test_go_oversized_output_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(results, "MAX_DOCUMENT_BYTES", 10)
    parsed = parse_go_json(go_lines({"Action": "pass", "Package": "p", "Test": "T"}), timed_out=True)
    assert (parsed.tests, parsed.unreadable, parsed.timed_out) == ({}, 1, True)


def test_exit_code_results() -> None:
    assert exit_code_results(0).tests == {SUITE_ID: "passed"}
    assert exit_code_results(1).failing == {SUITE_ID}
    assert exit_code_results(None).failing == {SUITE_ID}
    timed = exit_code_results(0, timed_out=True)
    assert timed.failing == {SUITE_ID} and timed.timed_out
