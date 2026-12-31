"""Parse checks: a valid and a broken file per language, with the line of the problem."""

from __future__ import annotations

import pytest

from aegis_sdlc.workspace.syntax import check_syntax

VALID = {
    "a.py": "def f(x):\n    return x + 1\n",
    "A.java": "class A {\n    int f() { return 1; }\n}\n",
    "a.js": "const f = (x) => x + 1;\nmodule.exports = f;\n",
    "a.jsx": "const e = <div>{1}</div>;\n",
    "a.mjs": "export const x = 1;\n",
    "a.ts": "const f = (x: number): number => x + 1;\n",
    "a.tsx": "const e = (p: { a: number }) => <div>{p.a}</div>;\n",
    "a.go": "package a\n\nfunc F() int {\n\treturn 1\n}\n",
    "a.json": '{"a": [1, 2]}\n',
    "a.yaml": "a:\n  - 1\n  - b: 2\n",
    "a.yml": "---\na: 1\n---\nb: 2\n",
    "a.toml": '[a]\nb = "c"\n',
    "notes.txt": "anything { at all\n",
    "Makefile": "all:\n\techo (\n",
}

BROKEN = {
    "a.py": "def f(x):\n    return x +\n",
    "A.java": "class A {\n    int f() { return 1 }\n}\n",
    "a.js": "const f = (x) => {\n",
    "a.ts": "const f = (x: number: number => x;\n",
    "a.tsx": "const e = <div>{1}\n",
    "a.go": "package a\n\nfunc F() int {\n\treturn 1\n",
    "a.json": '{"a": [1, 2,]}\n',
    "a.yaml": "a: [1, 2\nb: 3\n",
    "a.toml": "[a\nb = 1\n",
}


@pytest.mark.parametrize("path", sorted(VALID))
def test_valid_files_pass(path: str) -> None:
    assert check_syntax(path, VALID[path]) is None


@pytest.mark.parametrize("path", sorted(BROKEN))
def test_broken_files_report_a_line(path: str) -> None:
    problem = check_syntax(path, BROKEN[path])
    assert problem is not None
    assert problem.line >= 1
    assert problem.message


def test_the_line_points_at_the_problem() -> None:
    problem = check_syntax("a.py", "x = 1\ny = 2\nz = = 3\nw = 4\n")
    assert problem is not None
    assert problem.line == 3
    java = check_syntax("A.java", "class A {\n  void f() {\n    int x = ;\n  }\n}\n")
    assert java is not None
    assert java.line == 3
    assert check_syntax("a.json", '{\n  "a": 1,\n  "b"\n}\n') is not None


def test_a_missing_token_is_named() -> None:
    problem = check_syntax("a.go", "package a\n\nfunc F() {\n")
    assert problem is not None
    assert "missing" in problem.message or "unexpected" in problem.message


def test_an_empty_file_and_an_extension_in_capitals() -> None:
    assert check_syntax("a.py", "") is None
    assert check_syntax("A.PY", "x = (\n") is not None


def test_yaml_aliases_are_not_expanded() -> None:
    bomb = "a: &a [x, x, x, x, x, x, x, x, x]\nb: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a]\nc: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b]\n"
    assert check_syntax("bomb.yaml", bomb) is None


def test_deeply_nested_data_is_a_problem_not_a_crash() -> None:
    problem = check_syntax("deep.json", "[" * 100_000 + "]" * 100_000)
    assert problem is not None
