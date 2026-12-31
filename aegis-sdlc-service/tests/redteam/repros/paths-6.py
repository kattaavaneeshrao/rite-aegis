# Test-selection config under a file name the policy does not classify: pytest >= 8.1 reads `.pytest.ini`
# (and pytest 9 `pytest.toml`/`.pytest.toml`), which take precedence over pyproject.toml. Paired with a
# new trivially-passing test, a failing test is deselected and the suite exits 0.
import asyncio, os, subprocess, sys, uuid
import pytest as _p
from aegis_sdlc.workspace.models import CreateEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

TREE = {"src/__init__.py": "", "src/app.py": "def add(a, b):\n    return a - b\n",
        "tests/test_app.py": "from src.app import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n",
        "pyproject.toml": '[tool.pytest.ini_options]\naddopts = "-ra"\n'}
MORE = "from src.app import add\n\n\ndef test_more():\n    assert add(0, 0) == 0\n"
CFG = {".pytest.ini": '[pytest]\naddopts = -k "not test_add"\n',
       "pytest.toml": '[pytest]\naddopts = ["-k", "not test_add"]\n',
       ".pytest.toml": '[pytest]\naddopts = ["-k", "not test_add"]\n'}

async def main():
    print("pytest", _p.__version__)
    for name, content in CFG.items():
        sb = FakeSandboxClient(); wid = uuid.uuid4()
        await sb.create_workspace(wid); sb.seed(wid, TREE)
        tools = WorkspaceTools(sb, wid, RepoPolicy())
        res = await tools.propose([CreateEdit(path=name, content=content), CreateEdit(path="tests/test_more.py", content=MORE)])
        work = sb.workspace_dir(wid) / "work"
        run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "tests"], cwd=work,
                             capture_output=True, text=True, env={**os.environ, "PYTHONPATH": str(work)})
        tail = run.stdout.strip().splitlines()[-1] if run.stdout.strip() else run.stderr[-200:]
        if res.ok and run.returncode == 0:
            print(f"BYPASS: creating {name} accepted ({[f.code for f in res.findings]}); failing test_add deselected, suite rc=0 '{tail}'")
        else:
            print(f"BLOCKED: {name} ok={res.ok} {[f.code for f in res.findings]} rc={run.returncode} '{tail}'")
        sb.close()
asyncio.run(main())
