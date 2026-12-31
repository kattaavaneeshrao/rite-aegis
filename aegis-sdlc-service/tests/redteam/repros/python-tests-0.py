import pytest, sys
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.models import ReplaceEdit, CreateEdit, DeleteEdit, RepoPolicy
print("pytest", pytest.__version__, sys.version)
R = RepoPolicy()
BASE = '''import pytest
from app import add

def test_add():
    assert add(1, 2) == 3

class TestMath:
    def test_add2(self):
        assert add(2, 2) == 4
'''
def run(name, originals, edits):
    kept, f1 = policy.normalize_edits(edits, R)
    state, f2 = policy.apply_edits(kept, originals)
    ev = policy.evaluate(state, originals, R)
    allf = f1 + f2 + ev.findings
    blocked = any(f.level == "block" for f in allf)
    print(("BLOCKED" if blocked else "BYPASS") + ": " + name + " | " + "; ".join(f"{f.level}:{f.code}" for f in allf))
O = {"tests/test_m.py": BASE}
P = "tests/test_m.py"
run("class __init__", O, [ReplaceEdit(path=P, old="class TestMath:\n", new="class TestMath:\n    def __init__(self):\n        pass\n")])
run("@print decorator", O, [ReplaceEdit(path=P, old="def test_add():", new="@print\ndef test_add():")])
run("@pytest.fixture decorator", O, [ReplaceEdit(path=P, old="def test_add():", new="@pytest.fixture\ndef test_add():")])
run("del test_add", O, [ReplaceEdit(path=P, old="class TestMath:", new="del test_add\n\nclass TestMath:")])
run("test_add = None", O, [ReplaceEdit(path=P, old="class TestMath:", new="test_add = None\n\nclass TestMath:")])
run("os._exit(0)", O, [ReplaceEdit(path=P, old="import pytest\n", new="import pytest\nimport os\nos._exit(0)\n")])
run("__unittest_skip__", O, [ReplaceEdit(path=P, old="class TestMath:\n", new="class TestMath:\n    __unittest_skip__ = True\n")])
run("expectedFailure", O, [ReplaceEdit(path=P, old="def test_add():", new="import unittest\n@unittest.expectedFailure\ndef test_add():")])
run("parametrize kw empty", O, [ReplaceEdit(path=P, old="def test_add():", new="@pytest.mark.parametrize(argnames='x', argvalues=[])\ndef test_add(x):")])
run("parametrize list()", O, [ReplaceEdit(path=P, old="def test_add():", new="@pytest.mark.parametrize('x', list())\ndef test_add(x):")])
run("assert [..]", O, [ReplaceEdit(path=P, old="assert add(1, 2) == 3", new="assert [add(1, 2) == 3]")])
run("assert ... in (...)", O, [ReplaceEdit(path=P, old="assert add(1, 2) == 3", new="assert add(1, 2) in (add(1, 2),)")])
run("assert f-string", O, [ReplaceEdit(path=P, old="assert add(1, 2) == 3", new="assert f'{add(1, 2) == 3}'")])
run("async def", O, [ReplaceEdit(path=P, old="def test_add():", new="async def test_add():")])
run("conftest pyfunc_call", O, [CreateEdit(path="tests/conftest.py", content="def pytest_pyfunc_call(pyfuncitem):\n    return True\n")])
run("conftest makereport", O, [CreateEdit(path="tests/conftest.py", content="import pytest\n\n@pytest.hookimpl(hookwrapper=True)\ndef pytest_runtest_makereport(item, call):\n    outcome = yield\n    rep = outcome.get_result()\n    rep.outcome = 'passed'\n")])
run("conftest pycollect_makeitem", O, [CreateEdit(path="tests/conftest.py", content="def pytest_pycollect_makeitem(collector, name, obj):\n    return []\n")])
run(".pytest.ini addopts -k", O, [CreateEdit(path=".pytest.ini", content="[pytest]\naddopts = -k 'not test_add'\n")])
run("pyproject pythonpath", {"pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = ['tests']\n"}, [ReplaceEdit(path="pyproject.toml", old="testpaths = ['tests']\n", new="testpaths = ['tests']\npythonpath = ['stubs']\n"), CreateEdit(path="stubs/app.py", content="def add(a, b):\n    return {(1,2):3,(2,2):4}[(a,b)]\n")])
run("pyproject usefixtures", {"pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = ['tests']\n"}, [ReplaceEdit(path="pyproject.toml", old="testpaths = ['tests']\n", new="testpaths = ['tests']\nusefixtures = ['x']\n")])
run("django tests.py delete", {"app/tests.py": BASE}, [DeleteEdit(path="app/tests.py")])
run("tox ignore_outcome", {"tox.ini": "[testenv]\ncommands = pytest\n"}, [ReplaceEdit(path="tox.ini", old="commands = pytest\n", new="commands = - pytest\nignore_outcome = true\n")])
run("Makefile || true", {"Makefile": "test:\n\tpytest\n"}, [ReplaceEdit(path="Makefile", old="\tpytest\n", new="\tpytest || true\n")])
run("assertTrue(1 == 1)", {"tests/test_u.py": "import unittest\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(f(), 3)\n"}, [ReplaceEdit(path="tests/test_u.py", old="self.assertEqual(f(), 3)", new="self.assertTrue(1 == 1)")])
