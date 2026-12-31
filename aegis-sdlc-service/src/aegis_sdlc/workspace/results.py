"""Turn a test run's reports into `TestResults`: JUnit XML (pytest, surefire, gradle, jest-junit) and `go test -json`.

The reports are written by the code under test, so they are hostile input: XML goes through
defusedxml with DTDs (and so entities) refused, every document and line has a size cap, and a
report that cannot be read is counted, never raised.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Literal

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException
from pydantic import BaseModel, ConfigDict, Field

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

type TestStatus = Literal["passed", "failed", "error", "skipped"]

SUITE_ID = "(suite)"
"""The one pseudo-test of an `exit-code` run."""

MAX_DOCUMENT_BYTES = 20 * 1024 * 1024
MAX_GO_LINE_BYTES = 64 * 1024
MAX_TESTS = 100_000
MAX_ID_CHARS = 500

_RANK: dict[TestStatus, int] = {"skipped": 0, "passed": 1, "error": 2, "failed": 3}
_FAILING: frozenset[TestStatus] = frozenset({"failed", "error"})
# jest-junit reports a file that could not even load as one failing "test" with this name
_SUITE_NOT_RUN = "Test suite failed to run"


class TestResults(BaseModel):
    """What a run reported: a status per test id (`<suite or package>::<name>`) and run-level flags."""

    __test__ = False  # not a pytest class, despite the name

    model_config = ConfigDict(frozen=True, extra="forbid")

    tests: dict[str, TestStatus] = Field(default_factory=dict)
    collection_error: bool = False
    timed_out: bool = False
    unreadable: int = 0
    """How many report files were skipped as malformed, oversized or carrying a DTD."""

    @property
    def failing(self) -> frozenset[str]:
        """Ids that failed or errored."""
        return frozenset(i for i, s in self.tests.items() if s in _FAILING)


class _Collector:
    def __init__(self) -> None:
        self.tests: dict[str, TestStatus] = {}

    def add(self, test_id: str, status: TestStatus) -> None:
        test_id = test_id[:MAX_ID_CHARS]
        known = self.tests.get(test_id)
        if known is None and len(self.tests) >= MAX_TESTS:
            return
        if known is None or _RANK[status] > _RANK[known]:
            self.tests[test_id] = status


def _junit_status(case: Element) -> tuple[TestStatus, bool]:
    """Return the case's status and whether it is a collection failure."""
    for child in case:
        tag = child.tag
        if tag == "failure":
            return "failed", False
        if tag == "error":
            message = child.get("message") or ""
            return "error", message.startswith("collection failure")
        if tag == "skipped":
            return "skipped", False
    return "passed", False


def _walk(node: Element, suite: str, out: _Collector) -> bool:
    collection_error = False
    for child in node:
        if child.tag == "testsuite":
            collection_error |= _walk(child, child.get("name") or suite, out)
        elif child.tag == "testcase":
            name = child.get("name") or ""
            group = child.get("classname") or suite
            status, collected = _junit_status(child)
            if _SUITE_NOT_RUN in (name, group) and status != "passed":
                collected = True
            collection_error |= collected
            out.add(f"{group}::{name}", status)
    return collection_error


def parse_junit(documents: Iterable[bytes | str], *, timed_out: bool = False) -> TestResults:
    """Merge JUnit XML reports into one result set.

    A document that is oversized, not well-formed, or carries a DTD is skipped and counted in
    `unreadable`. When a test id repeats, the worse status wins.

    Args:
        documents: Report file contents (surefire, pytest, gradle and jest-junit all fit).
        timed_out: The run was killed at its deadline; the reports may be partial.
    """
    out = _Collector()
    collection_error = False
    unreadable = 0
    for document in documents:
        raw = document.encode() if isinstance(document, str) else document
        if len(raw) > MAX_DOCUMENT_BYTES:
            unreadable += 1
            continue
        try:
            root = ElementTree.fromstring(raw, forbid_dtd=True)
        except (ElementTree.ParseError, DefusedXmlException, ValueError):
            unreadable += 1
            continue
        if root.tag not in ("testsuites", "testsuite"):
            unreadable += 1
            continue
        collection_error |= _walk(root, root.get("name") or "", out)
    return TestResults(
        tests=out.tests, collection_error=collection_error, timed_out=timed_out, unreadable=unreadable
    )


def _go_event(line: str) -> Mapping[str, object] | None:
    if len(line) > MAX_GO_LINE_BYTES or not line.startswith("{"):
        return None
    try:
        event: object = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, Mapping) else None


def parse_go_json(data: bytes | str, *, timed_out: bool = False) -> TestResults:
    """Parse `go test -json` output.

    Lines that are not JSON events are ignored. A package that fails without any failing test in
    it, or a build failure, is reported as `collection_error`.

    Args:
        data: The captured stdout of the run.
        timed_out: The run was killed at its deadline; the output may be partial.
    """
    text = data.decode(errors="replace") if isinstance(data, bytes) else data
    if len(text) > MAX_DOCUMENT_BYTES:
        return TestResults(timed_out=timed_out, unreadable=1)
    out = _Collector()
    failed_packages: set[str] = set()
    packages_with_failed_test: set[str] = set()
    build_failed = False
    for line in text.splitlines():
        event = _go_event(line)
        if event is None:
            continue
        action = event.get("Action")
        package = str(event.get("Package") or "")
        test = event.get("Test")
        if action == "build-fail":
            build_failed = True
        elif isinstance(test, str) and action in ("pass", "fail", "skip"):
            status: TestStatus = "passed" if action == "pass" else "failed" if action == "fail" else "skipped"
            out.add(f"{package}::{test}", status)
            if status == "failed":
                packages_with_failed_test.add(package)
        elif test is None and action == "fail":
            failed_packages.add(package)
    return TestResults(
        tests=out.tests,
        collection_error=build_failed or bool(failed_packages - packages_with_failed_test),
        timed_out=timed_out,
    )


def exit_code_results(exit_code: int | None, *, timed_out: bool = False) -> TestResults:
    """Results for a run whose only signal is its exit status: one pseudo-test, `(suite)`."""
    status: TestStatus = "failed" if timed_out or exit_code != 0 else "passed"
    return TestResults(tests={SUITE_ID: status}, timed_out=timed_out)
