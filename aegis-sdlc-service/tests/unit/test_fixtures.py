"""The sample repos: each plant patch applies cleanly and breaks one thing, and detection reads each as expected."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from aegis_sdlc.workspace.detect import BuildPlan, detect
from tests.fakes.repo_files import MemoryFiles

FIXTURES = Path(__file__).resolve().parents[2] / "images" / "workspace" / "fixtures"
NAMES = ["python-tiny", "node-tiny", "maven-tiny", "go-tiny"]
_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def load(name: str) -> dict[str, str]:
    root = FIXTURES / name
    return {p.relative_to(root).as_posix(): p.read_text() for p in root.rglob("*") if p.is_file()}


def apply_patch(files: dict[str, str], patch: str) -> dict[str, str]:
    """Apply a unified diff of whole-file hunks, failing on any context mismatch."""
    out = dict(files)
    lines = patch.splitlines()
    i = 0
    while i < len(lines):
        assert lines[i].startswith("--- a/"), lines[i]
        path = lines[i][len("--- a/") :]
        assert lines[i + 1] == f"+++ b/{path}"
        source = out[path].splitlines()
        result: list[str] = []
        cursor = 0
        i += 2
        while i < len(lines) and lines[i].startswith("@@"):
            match = _HUNK.fullmatch(lines[i])
            assert match is not None
            start = int(match.group(1)) - 1
            result.extend(source[cursor:start])
            cursor = start
            i += 1
            while i < len(lines) and lines[i][:1] in (" ", "-", "+"):
                tag, text = lines[i][0], lines[i][1:]
                if tag in (" ", "-"):
                    assert source[cursor] == text, f"{path}: context mismatch at line {cursor + 1}"
                    cursor += 1
                if tag in (" ", "+"):
                    result.append(text)
                i += 1
        result.extend(source[cursor:])
        out[path] = "\n".join(result) + "\n"
    return out


@pytest.mark.parametrize("name", NAMES)
def test_plant_patch_applies_and_changes_exactly_one_line(name: str) -> None:
    files = load(name)
    patched = apply_patch(files, files[".plant.patch"])
    changed = [p for p in files if patched.get(p) != files[p] and p != ".plant.patch"]
    assert len(changed) == 1
    before, after = files[changed[0]].splitlines(), patched[changed[0]].splitlines()
    assert len(before) == len(after)
    assert sum(1 for b, a in zip(before, after, strict=True) if b != a) == 1


@pytest.mark.parametrize("name", NAMES)
def test_fixture_has_a_module_and_three_to_five_tests(name: str) -> None:
    files = load(name)
    test_sources = [
        t for p, t in files.items() if re.search(r"(test_.*\.py|\.test\.js|Test\.java|_test\.go)$", p)
    ]
    assert len(test_sources) == 1
    count = len(re.findall(r"^\s*(?:def test_|test\(|@Test|func Test)", test_sources[0], re.MULTILINE))
    assert 3 <= count <= 5


@pytest.mark.parametrize(
    ("name", "stack", "image", "source", "fmt"),
    [
        ("python-tiny", "python", "python-3.12", "workflow", "junit"),
        ("node-tiny", "node", "node-20", "files", "junit"),
        ("maven-tiny", "maven", "maven-3.9-jdk-17", "files", "junit"),
        ("go-tiny", "go", "go-1.22", "files", "go-json"),
    ],
)
async def test_detection_over_each_fixture(name: str, stack: str, image: str, source: str, fmt: str) -> None:
    plan = await detect(MemoryFiles(load(name)))
    assert isinstance(plan, BuildPlan)
    assert (plan.stack, plan.image_key, plan.source, plan.result_format) == (stack, image, source, fmt)


async def test_python_tiny_plan_comes_from_its_workflow() -> None:
    plan = await detect(MemoryFiles(load("python-tiny")))
    assert isinstance(plan, BuildPlan)
    assert plan.install == "python -m pip install --upgrade pip && pip install pytest"
    assert plan.test == "pytest -q --junitxml=/src/.sdlc-results/junit.xml"
