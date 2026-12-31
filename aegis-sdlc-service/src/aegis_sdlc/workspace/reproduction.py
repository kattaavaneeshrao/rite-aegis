"""What the tester needs to judge added test files per stack: the Go tests a file declares, and compile errors as RED.

Results are keyed differently per stack (pytest and surefire by module or class, jest by file path, `go test`
by package and function name), so `compare` maps a test file to its results with what this module supplies.
A compiled stack has one more way for an added test to fail on the unchanged code: it does not build there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence

from aegis_sdlc.workspace.detect import RepoFiles, Stack

# `go test` runs Test* (the character after `Test` must not be a lower-case letter), Example* and Fuzz* functions
_GO_TEST = re.compile(r"^func\s+((?:Test|Fuzz|Example)(?:[^a-z\s(]\w*)?)\s*\(", re.MULTILINE)
_GO_NOT_TESTS = frozenset({"TestMain"})

_COMPILE_FAILURE = re.compile(
    r"COMPILATION ERROR|Compilation failure|Execution failed for task ':(?:[\w-]+:)*compile\w*'"
    r"|Task :(?:[\w-]+:)*compile\w*Test\w* FAILED|:compile\w*Test\w*\s+FAILED"
)
# the source file of a compiler error: Maven `/p/X.java:[9,35]`, javac `/p/X.java:9: error`, kotlinc `/p/X.kt:9:5`
# and `e: file:///p/X.kt: (9, 5)`
_ERROR_LOCATION = re.compile(
    r"(?P<path>[^\s\[\]()]+\.(?:java|kt))(?::\[\d+,\d+\]|:\d+: error|:\d+:\d+|: \(\d+, \d+\))"
)
_COMPILED_STACKS: frozenset[Stack] = frozenset({"maven", "gradle"})


def go_test_names(source: str) -> frozenset[str]:
    """The names of the functions `go test` would run that this Go file declares."""
    return frozenset(name for name in _GO_TEST.findall(source) if name not in _GO_NOT_TESTS)


async def declared_go_tests(files: RepoFiles, added: Iterable[str]) -> dict[str, frozenset[str]]:
    """The test names each added `_test.go` file declares (files that cannot be read declare none)."""
    out: dict[str, frozenset[str]] = {}
    for path in added:
        if path.endswith(".go"):
            out[path] = go_test_names(await files.read(path) or "")
    return out


def _is_added(location: str, added: Sequence[str]) -> bool:
    location = location.removeprefix("file://").replace("\\", "/")
    return any(location == a or location.endswith(f"/{a}") for a in added)


def compile_errors_only_in(output: str, files: Sequence[str]) -> bool | None:
    """Are all compiler errors in the output in these files? None when the output names no source file."""
    locations = [m.group("path") for m in _ERROR_LOCATION.finditer(output)]
    if not locations:
        return None
    return all(_is_added(location, files) for location in locations)


def build_failed_on_added(
    stack: Stack,
    output: str,
    exit_code: int | None,
    added: Sequence[str],
    *,
    base_builds: bool,
) -> bool:
    """Did a compiled stack's run fail to build, and only because of the added test files?

    That is the expected RED of a test written before the code it tests. It is judged strictly: the run must
    have failed with a compile failure, every compiler error the output names must be in an added file, and
    when the output names none, the unchanged code without those files must be known to build (`base_builds`),
    so a break that was there already is never read as the added tests failing.

    Args:
        stack: The plan's stack; only Maven and Gradle (Java and Kotlin) are judged here, `go test` reports
            a failed build through its own events.
        output: The tail of the run's output.
        exit_code: The test step's exit code.
        added: The added test files, as workspace paths.
        base_builds: Base without the added files ran its tests (it builds).
    """
    if stack not in _COMPILED_STACKS or exit_code in (None, 0) or not _COMPILE_FAILURE.search(output):
        return False
    only_added = compile_errors_only_in(output, added)
    return only_added if only_added is not None else base_builds
