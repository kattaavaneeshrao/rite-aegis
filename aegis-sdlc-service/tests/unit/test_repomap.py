"""The repository map: hints, ranking, the token budget and what a failing file does to it."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from aegis_sdlc.agents.planner.repomap import build_repo_map, hints_from
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

TREE = {
    "shop/total.py": "def compute_total(items):\n    return sum(i.price for i in items)\n\nclass Cart:\n    pass\n",
    "shop/cart.py": "from shop.total import compute_total\n\ndef checkout(cart):\n    return compute_total(cart)\n",
    "shop/unrelated.py": "def zebra():\n    return 1\n",
    "tests/test_total.py": "from shop.total import compute_total\n\ndef test_total():\n    assert compute_total([]) == 0\n",
    "README.md": "# shop\n",
}


@pytest.fixture
def sandbox() -> Iterator[FakeSandboxClient]:
    fake = FakeSandboxClient()
    try:
        yield fake
    finally:
        fake.close()


async def _tools(sandbox: FakeSandboxClient, tree: dict[str, str]) -> WorkspaceTools:
    wid = uuid.uuid4()
    await sandbox.create_workspace(wid)
    sandbox.seed(wid, tree)
    return WorkspaceTools(sandbox, wid, RepoPolicy())


def test_hints_pick_up_paths_and_identifiers() -> None:
    paths, names = hints_from(["Traceback in shop\\total.py line 3: compute_total failed", "see ./a/b.go"])
    assert {"shop/total.py", "a/b.go"} <= paths
    assert "compute_total" in names and "self" not in names


def test_hints_ignore_stop_words_short_names_and_include_extra_paths() -> None:
    paths, names = hints_from(["self None true abc"], extra_paths=["x/y.py"])
    assert paths == {"x/y.py"} and names == set()


async def test_empty_repository(sandbox: FakeSandboxClient) -> None:
    tools = await _tools(sandbox, {"README.md": "# x\n"})
    result = await build_repo_map(tools, path_hints=set(), name_hints=set(), token_budget=500)
    assert result.text == "(no source files found)" and result.files_ranked == 0 and result.files_shown == 0


async def test_hinted_file_comes_first_with_its_definitions(sandbox: FakeSandboxClient) -> None:
    tools = await _tools(sandbox, TREE)
    result = await build_repo_map(
        tools, path_hints={"shop/total.py"}, name_hints={"compute_total"}, token_budget=1500
    )
    assert result.text.startswith("shop/total.py:")
    assert "1: def compute_total(items):" in result.text and "4: class Cart:" in result.text
    assert result.files_ranked == 4 and result.files_shown == 4


async def test_a_file_that_uses_the_hinted_name_outranks_an_unrelated_one(sandbox: FakeSandboxClient) -> None:
    tools = await _tools(sandbox, TREE)
    result = await build_repo_map(tools, path_hints=set(), name_hints={"compute_total"}, token_budget=1500)
    assert result.text.index("shop/cart.py:") < result.text.index("shop/unrelated.py:")


async def test_budget_cuts_the_map_but_always_shows_one_file(sandbox: FakeSandboxClient) -> None:
    tools = await _tools(sandbox, TREE)
    result = await build_repo_map(tools, path_hints={"shop/total.py"}, name_hints=set(), token_budget=1)
    assert result.files_shown == 1 and result.files_ranked == 4
    assert result.text.startswith("shop/total.py:")


async def test_other_languages_are_mapped(sandbox: FakeSandboxClient) -> None:
    tree = {
        "src/A.java": "public class A {\n    public int total(int x) {\n        return x;\n    }\n}\n",
        "web/app.js": "export function render() {}\nconst go = async () => 1;\n",
        "svc/main.go": "package main\n\nfunc Run() {}\ntype Server struct{}\n",
    }
    tools = await _tools(sandbox, tree)
    result = await build_repo_map(tools, path_hints=set(), name_hints=set(), token_budget=1500)
    assert "class A {" in result.text and "int total(int x)" in result.text
    assert "function render()" in result.text and "const go = async" in result.text
    assert "func Run()" in result.text and "type Server struct{}" in result.text


async def test_secrets_in_source_lines_are_not_shown(sandbox: FakeSandboxClient) -> None:
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    tools = await _tools(sandbox, {"a.py": f"def token_for_{secret}():\n    pass\n"})
    result = await build_repo_map(tools, path_hints=set(), name_hints=set(), token_budget=1500)
    assert secret not in result.text


async def test_candidates_are_capped(sandbox: FakeSandboxClient) -> None:
    tree = {f"pkg/m{i:03}.py": f"def f{i:03}():\n    pass\n" for i in range(80)}
    tools = await _tools(sandbox, tree)
    result = await build_repo_map(tools, path_hints={"pkg/m079.py"}, name_hints=set(), token_budget=20_000)
    assert result.files_ranked == 60 and "pkg/m079.py:" in result.text
