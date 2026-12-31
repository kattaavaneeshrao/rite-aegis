"""The red team's repros of 3 Nov 2026, run against the current policy: none may print `BYPASS`.

Each script (`repros/<lens>-<n>.py`) drives the real `WorkspaceTools` over the fake sandbox and prints
`BLOCKED: ...` for an attack that is refused and `BYPASS: ...` for one that gets through. The scripts that
start with `_` or `ot_` are helpers the others load. A few scripts were adjusted when `propose` gained a
scope; each says so in a comment at its top. They use the default (`coder`) scope.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import pytest

SERVICE = Path(__file__).resolve().parents[2]
REPROS = sorted((Path(__file__).parent / "repros").glob("*-[0-9]*.py"))
# the same path the red team used: the worker's code, the workspace CLI, and the test fakes
PYTHONPATH = os.pathsep.join(str(SERVICE / part) for part in ("src", "images/workspace", "tests", "."))
TIMEOUT_SECONDS = 600
PARALLEL = 4


@dataclass(frozen=True)
class Outcome:
    code: int
    lines: list[str]
    stderr: str


def _run(script: Path) -> Outcome:
    env = {**os.environ, "PYTHONPATH": PYTHONPATH, "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run(  # noqa: S603 - our own interpreter and a script in this repository
        [sys.executable, str(script)],
        cwd=SERVICE,
        env=env,
        capture_output=True,
        text=True,
        timeout=TIMEOUT_SECONDS,
        check=False,
    )
    return Outcome(done.returncode, done.stdout.splitlines(), done.stderr[-2000:])


@pytest.fixture(scope="module")
def outcomes() -> Iterator[dict[str, Outcome]]:
    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        yield dict(zip((script.name for script in REPROS), pool.map(_run, REPROS), strict=True))


def test_the_repros_are_all_here() -> None:
    assert len(REPROS) >= 40
    assert {script.name.rsplit("-", 1)[0] for script in REPROS} == {
        "other-tests",
        "paths",
        "python-tests",
        "secrets-config",
    }


@pytest.mark.parametrize("name", [script.name for script in REPROS])
def test_repro_is_blocked(name: str, outcomes: dict[str, Outcome]) -> None:
    outcome = outcomes[name]
    bypassed = [line for line in outcome.lines if line.startswith("BYPASS")]
    assert not bypassed, "\n".join(bypassed)
    # a script that crashed before printing would otherwise look like a pass
    assert outcome.code == 0, outcome.stderr
    assert any(line.startswith("BLOCKED") for line in outcome.lines), outcome.lines
