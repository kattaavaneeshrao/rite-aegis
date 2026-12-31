"""The edit policy: one test per rule, per language where the rule is per language."""

from __future__ import annotations

import time

import pytest

from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.models import (
    CreateEdit,
    DeleteEdit,
    Edit,
    PolicyFinding,
    ReplaceEdit,
    RepoPolicy,
)

REPO = RepoPolicy()


def codes(findings: list[PolicyFinding], level: str = "block") -> set[str]:
    return {f.code for f in findings if f.level == level}


# --- paths -----------------------------------------------------------------------------------


def test_normalize_path_cleans_and_applies_nfc() -> None:
    assert policy.normalize_path("a//b/./c.py") == "a/b/c.py"
    assert policy.normalize_path("e\u0301.py") == "\u00e9.py"
    assert policy.normalize_path("", allow_root=True) == ""
    assert policy.normalize_path("./", allow_root=True) == ""


@pytest.mark.parametrize(
    "path",
    [
        "../a",
        "a/../b",
        "a/..",
        "/etc/passwd",
        "C:/x",
        "c:x",
        "a\\b",
        "a\x00b",
        "a/b.",
        "a/b ",
        "a/ b",
        "a/b:stream",
        "a/b\u202ec",
        "a/b\u200bc",
        "a/b\nc",
        "x" * 401,
        "a/" + "y" * 300,
        "",
        ".",
    ],
)
def test_normalize_path_refuses(path: str) -> None:
    with pytest.raises(policy.PathError):
        policy.normalize_path(path)


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".ENV",
        "app/.env.local",
        "prod.env",
        "keys/server.pem",
        "deploy/id_rsa",
        "deploy/id_ed25519.pub",
        "src/main/resources/application-prod.yml",
        "src/main/resources/Application.Properties",
        "config.yaml",
        "CONFIG.YAML",
        "x_state.json",
        "lib/dep.jar",
        "data/app.sqlite3",
        ".git/config",
        "sub/.git/config",
        ".sdlc/notes",
        ".SDLC/notes",
        "home/.ssh/known_hosts",
        ".aws/credentials",
        ".npmrc",
        "secrets.json",
        "config/my_credentials.txt",
        "password.txt",
        "terraform.tfstate",
        # fullwidth lookalike of `.env` folds to the real name
        "\uff0e\uff45\uff4e\uff56",
    ],
)
def test_hidden_paths(path: str) -> None:
    assert policy.is_hidden(path)


@pytest.mark.parametrize(
    "path",
    [
        "src/app.py",
        "credentials.py",
        "src/Password.java",
        "secret_santa.go",
        "web/secret.tsx",
    ],
)
def test_plain_source_with_a_suspicious_name_is_not_hidden(path: str) -> None:
    assert not policy.is_hidden(path)


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/ci.yml",
        ".GitHub/workflows/ci.yml",
        "sub/.github/x",
        ".gitlab-ci.yml",
        ".circleci/config.yml",
        "Jenkinsfile",
        "ci/Jenkinsfile.prod",
        "azure-pipelines.yml",
        ".devcontainer/devcontainer.json",
        "CODEOWNERS",
        "docs/CODEOWNERS",
        ".git/hooks/pre-commit",
        ".sdlc/state",
        ".gitattributes",
        ".gitmodules",
    ],
)
def test_protected_floor(path: str) -> None:
    assert policy.is_protected(path)
    assert policy.is_protected(path, RepoPolicy(protected_paths=("unrelated/**",)))


def test_repository_paths_extend_the_floor_and_cannot_remove_it() -> None:
    repo = RepoPolicy(protected_paths=("infra/**", "*.lock", "docs/api.md"))
    assert policy.is_protected("infra/main.tf", repo)
    assert policy.is_protected("deep/poetry.lock", repo)
    assert policy.is_protected("docs/api.md", repo)
    assert not policy.is_protected("docs/other.md", repo)
    assert not policy.is_protected("src/app.py", repo)
    assert not policy.is_protected("src/app.py")
    # nothing in a repository's list can switch the floor off
    assert policy.is_protected(".github/ci.yml", RepoPolicy(protected_paths=("!.github/**", "")))


def test_protected_pattern_validation() -> None:
    assert policy.validate_protected_patterns(["a/**", "*.lock"]) == ("a/**", "*.lock")
    for bad in ("", "  ", "a\\b", "x" * 201, "a\x00"):
        with pytest.raises(ValueError, match="not a usable"):
            policy.validate_protected_patterns([bad])


@pytest.mark.parametrize(
    "path",
    [
        "tests/a.txt",
        "src/test/java/x/Thing.java",
        "pkg/__tests__/a.ts",
        "test_a.py",
        "a_test.py",
        "a_tests.py",
        "conftest.py",
        "pkg/a_test.go",
        "web/a.test.js",
        "web/a.spec.ts",
        "web/a.test.tsx",
        "web/Button.spec.tsx",
        "src/FooTest.java",
        "src/FooTests.java",
        "src/TestFoo.java",
        "Tests/Upper.py",
    ],
)
def test_test_paths(path: str) -> None:
    assert policy.is_test_path(path)


@pytest.mark.parametrize(
    "path", ["src/app.py", "src/Main.java", "web/index.ts", "pkg/server.go", "testament.txt"]
)
def test_other_paths_are_not_test_paths(path: str) -> None:
    assert not policy.is_test_path(path)


def test_language_of() -> None:
    assert [policy.language_of(p) for p in ("a.py", "A.java", "a.jsx", "a.TSX", "a.go", "a.rb")] == [
        "python",
        "java",
        "js",
        "js",
        "go",
        None,
    ]


# --- edits -----------------------------------------------------------------------------------


def test_replace_must_match_exactly_once_and_hints_the_line() -> None:
    originals: dict[str, str | None] = {"a.py": "x = 1\ny = 2\nx = 1\n"}
    state, findings = policy.apply_edits([ReplaceEdit(path="a.py", old="y = 2", new="y = 3")], originals)
    assert state == {"a.py": "x = 1\ny = 3\nx = 1\n"}
    assert findings == []

    _, ambiguous = policy.apply_edits([ReplaceEdit(path="a.py", old="x = 1", new="x = 9")], originals)
    assert codes(ambiguous) == {"ambiguous_match"}
    assert "2 time(s)" in ambiguous[0].message

    _, missing = policy.apply_edits([ReplaceEdit(path="a.py", old="y = 22\nmore", new="")], originals)
    assert codes(missing) == {"no_match"}
    assert "line(s) [" not in missing[0].message

    _, near = policy.apply_edits([ReplaceEdit(path="a.py", old="  y = 2\nzzz", new="")], originals)
    assert "[2]" in near[0].message

    _, empty = policy.apply_edits([ReplaceEdit(path="a.py", old="", new="x")], originals)
    assert codes(empty) == {"no_match"}


def test_replace_keeps_crlf_files_crlf() -> None:
    state, findings = policy.apply_edits(
        [ReplaceEdit(path="a.txt", old="one\ntwo", new="one\nTWO")], {"a.txt": "one\r\ntwo\r\nthree\r\n"}
    )
    assert findings == []
    assert state["a.txt"] == "one\r\nTWO\r\nthree\r\n"


def test_create_must_not_exist_and_delete_must_exist() -> None:
    originals: dict[str, str | None] = {"here.py": "x\n", "gone.py": None}
    _, exists = policy.apply_edits([CreateEdit(path="here.py", content="y")], originals)
    assert codes(exists) == {"exists"}
    _, missing = policy.apply_edits([DeleteEdit(path="gone.py")], originals)
    assert codes(missing) == {"missing"}
    _, replace_missing = policy.apply_edits([ReplaceEdit(path="gone.py", old="a", new="b")], originals)
    assert codes(replace_missing) == {"missing"}
    state, findings = policy.apply_edits(
        [CreateEdit(path="gone.py", content="new\n"), DeleteEdit(path="here.py")], originals
    )
    assert findings == []
    assert state == {"gone.py": "new\n", "here.py": None}


def test_edits_in_one_proposal_see_each_other() -> None:
    state, findings = policy.apply_edits(
        [
            CreateEdit(path="n.py", content="a = 1\n"),
            ReplaceEdit(path="n.py", old="a = 1", new="a = 2"),
            DeleteEdit(path="n.py"),
            CreateEdit(path="n.py", content="again\n"),
        ],
        {"n.py": None},
    )
    assert findings == []
    assert state == {"n.py": "again\n"}


def test_normalize_edits_refuses_bad_hidden_and_protected_paths() -> None:
    edits: list[Edit] = [
        DeleteEdit(path="../x.py"),
        CreateEdit(path=".env", content="A=1"),
        CreateEdit(path=".github/workflows/x.yml", content="on: push"),
        CreateEdit(path="infra/main.tf", content=""),
        CreateEdit(path="src/ok.py", content=""),
    ]
    kept, findings = policy.normalize_edits(edits, RepoPolicy(protected_paths=("infra/**",)))
    assert [e.path for e in kept] == ["src/ok.py"]
    assert [f.code for f in findings] == ["bad_path", "hidden_path", "protected_path", "protected_path"]


def test_normalize_edits_catches_one_file_spelled_two_ways() -> None:
    kept, findings = policy.normalize_edits(
        [CreateEdit(path="src/A.py", content=""), CreateEdit(path="src/a.py", content="")], REPO
    )
    assert [e.path for e in kept] == ["src/A.py"]
    assert codes(findings) == {"bad_path"}


def test_normalize_edits_needs_edits_and_caps_their_number() -> None:
    assert codes(policy.normalize_edits([], REPO)[1]) == {"empty"}
    many: list[Edit] = [DeleteEdit(path=f"f{i}.py") for i in range(policy.MAX_EDITS + 1)]
    assert codes(policy.normalize_edits(many, REPO)[1]) == {"too_many_files"}


def test_evaluate_counts_files_and_lines_and_caps_them() -> None:
    originals: dict[str, str | None] = {f"f{i}.txt": "a\n" for i in range(10)}
    state: dict[str, str | None] = {f"f{i}.txt": "b\n" for i in range(10)}
    result = policy.evaluate(state, originals, REPO)
    assert codes(result.findings) == {"too_many_files"}
    assert result.blocked
    assert len(result.files) == 10

    lines = policy.evaluate({"big.txt": "x\n" * 401}, {"big.txt": None}, REPO)
    assert codes(lines.findings) == {"too_many_lines"}
    assert lines.files[0].added == 401

    small = RepoPolicy(max_files_changed=1, max_lines_changed=3)
    two = policy.evaluate({"a.txt": "1\n2\n", "b.txt": "x\n"}, {"a.txt": None, "b.txt": None}, small)
    assert codes(two.findings) == {"too_many_files"}
    assert codes(policy.evaluate({"a.txt": "1\n2\n3\n4\n"}, {"a.txt": None}, small).findings) == {
        "too_many_lines"
    }


def test_evaluate_builds_a_diff_and_flags_a_change_that_changes_nothing() -> None:
    result = policy.evaluate(
        {"a.txt": "one\nTWO\n", "b.txt": None}, {"a.txt": "one\ntwo\n", "b.txt": "x"}, REPO
    )
    assert not result.blocked
    assert [(f.path, f.action, f.added, f.removed) for f in result.files] == [
        ("a.txt", "modify", 1, 1),
        ("b.txt", "delete", 0, 1),
    ]
    assert "--- a/a.txt\n+++ b/a.txt" in result.diff
    assert "-two\n+TWO\n" in result.diff
    assert "+++ /dev/null" in result.diff

    nothing = policy.evaluate({"a.txt": "same"}, {"a.txt": "same"}, REPO)
    assert codes(nothing.findings) == {"no_change"}

    no_newline = policy.evaluate({"a.txt": "x"}, {"a.txt": "y"}, REPO)
    assert "\\ No newline at end of file" in no_newline.diff


# --- one file's result: size, text, secrets, risky ----------------------------------------------


def test_file_size_cap() -> None:
    big = "x" * (policy.MAX_FILE_BYTES + 1)
    assert codes(policy.check_result("a.txt", None, big)) == {"too_big"}
    assert policy.check_result("a.txt", None, "x" * policy.MAX_FILE_BYTES) == []


@pytest.mark.parametrize(
    "chunk", ["x", "password", 'token="', "a=", "-----BEGIN ", "ghp_", "AKIA", "sk-", '"a" + "', "\\x6"]
)
def test_one_huge_line_is_checked_in_reasonable_time(chunk: str) -> None:
    line = (chunk * (policy.MAX_FILE_BYTES // len(chunk)))[: policy.MAX_FILE_BYTES]
    started = time.monotonic()
    policy.check_result("a.txt", None, line)
    policy.check_result("a.yml", None, line)
    policy.check_result("a.py", "x\n", "x\n" + line)
    policy.redact(line)
    assert time.monotonic() - started < 5


def test_text_only() -> None:
    assert codes(policy.check_result("a.txt", None, "a\x00b")) == {"not_text"}
    assert codes(policy.check_result("a.txt", None, "lone \ud800 surrogate")) == {"not_text"}


def test_invisible_and_bidirectional_characters_are_refused_in_added_lines() -> None:
    assert codes(policy.check_result("a.py", "x = 1\n", "x = 1\nif a: \u202e # b\n")) == {"hidden_unicode"}
    assert codes(policy.check_result("a.py", None, "x = '\u200b'\n")) == {"hidden_unicode"}
    # already in the file: not this change's doing
    assert policy.check_result("a.py", "x = '\u200b'\n", "x = '\u200b'\ny = 1\n") == []


@pytest.mark.parametrize(
    "line",
    [
        "gh = 'ghp_" + "a" * 30 + "'",
        "t = 'github_pat_" + "b" * 30 + "'",
        "t = 'gho_" + "c" * 30 + "'",
        "k = 'AKIA" + "A" * 16 + "'",
        "k = 'AIza" + "x" * 35 + "'",
        "s = 'xoxb-1234567890-abcdef'",
        "-----BEGIN RSA PRIVATE KEY-----",
        "j = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnop'",
        "k = 'sk-" + "d" * 30 + "'",
        "k = 'glpat-" + "e" * 25 + "'",
        'db_password = "hunter2hunter2"',
        '"api_key": "abcdef123456"',
        "TOKEN: 'abcdefgh'",
        # unicode compatibility forms fold to the real thing
        "k = '\uff21\uff2b\uff29\uff21" + "A" * 16 + "'",
    ],
)
def test_secret_added(line: str) -> None:
    assert codes(policy.check_result("src/a.py", "x = 1\n", f"x = 1\n{line}\n")) == {"secret_added"}


@pytest.mark.parametrize(
    "text",
    [
        # pieces of a literal joined with +
        'token = "ghp_" + "' + "a" * 30 + '"\n',
        # adjacent literals across lines (implicit concatenation)
        'k = ("AKIA"\n     "' + "A" * 16 + '")\n',
        # operator at the end of the line
        'k = "-----BEGIN " + \\\n    "PRIVATE KEY-----"\n',
        # the name and value on different lines
        'db_password =\n    "hunter2hunter2"\n',
        # hex and unicode escapes
        'k = "\\x67hp_' + "a" * 30 + '"\n',
        'k = "\\u0041KIA' + "B" * 16 + '"\n',
        # text blocks and template literals joined with +
        "k = `ghp_` + `" + "z" * 30 + "`\n",
    ],
)
def test_secrets_split_across_pieces_are_still_found(text: str) -> None:
    assert "secret_added" in codes(policy.check_result("src/a.py", "x = 1\n", "x = 1\n" + text))


def test_unquoted_secrets_in_configuration_files() -> None:
    assert codes(policy.check_result("deploy/app.yml", "a: 1\n", "a: 1\npassword: hunter2hunter2\n")) == {
        "secret_added"
    }
    assert codes(policy.check_result("app.properties", None, "db.token=abcdefghijkl\n")) == {"secret_added"}
    # references and placeholders are not secrets
    assert policy.check_result("deploy/app.yml", None, "password: ${DB_PASSWORD}\ntoken: <fill-me>\n") == []
    # the same text in code is not a quoted literal
    assert policy.check_result("a.py", None, "password = os.environ['DB']\n") == []


def test_a_secret_already_in_the_file_is_not_blamed_on_the_change() -> None:
    old = 'db_password = "hunter2hunter2"\nx = 1\n'
    assert policy.check_result("a.py", old, old.replace("x = 1", "x = 2")) == []


def test_redact_hides_credentials_and_keeps_code() -> None:
    text = 'url = "x"\ndb_password = "hunter2hunter2"\nk = "ghp_' + "a" * 30 + '"\nname = "ok"\n'
    out = policy.redact(text)
    assert "hunter2hunter2" not in out
    assert "ghp_" not in out
    assert 'url = "x"' in out
    assert 'name = "ok"' in out
    assert "db_password = [redacted]" in out
    assert policy.redact("-----BEGIN PRIVATE KEY-----") == "[redacted]"


@pytest.mark.parametrize(
    ("path", "line", "what"),
    [
        ("a.py", "eval(x)", "eval()"),
        ("a.py", "exec(x)", "exec()"),
        ("a.py", "os.system(x)", "os.system()"),
        ("a.py", "run(c, shell=True)", "a shell command"),
        ("a.py", "pickle.loads(b)", "pickle"),
        ("a.py", "get(u, verify=False)", "certificate"),
        ("a.py", "subprocess.run(c)", "subprocess"),
        ("A.java", "Runtime.getRuntime().exec(cmd);", "Runtime.exec"),
        ("A.java", "new ProcessBuilder(cmd);", "ProcessBuilder"),
        ("a.js", "eval(code)", "eval()"),
        ("a.ts", "const cp = require('child_process')", "child_process"),
        ("a.tsx", "const f = new Function('a', 'return a')", "new Function()"),
        ("a.go", 'import "os/exec"', "os/exec"),
    ],
)
def test_risky_constructs_warn_but_do_not_block(path: str, line: str, what: str) -> None:
    findings = policy.check_result(path, "", f"{line}\n")
    assert [f.level for f in findings] == ["warn"]
    assert findings[0].code == "risky_code"
    assert what in findings[0].message


# --- test weakening -----------------------------------------------------------------------------

PY_OLD = """import pytest


def test_add():
    assert add(1, 2) == 3
    assert add(0, 0) == 0


class TestMore:
    def test_neg(self):
        assert add(-1, -1) == -2
"""


def weakens(path: str, old: str, new: str) -> set[str]:
    return codes(policy.check_tests(path, old, new))


def test_python_changes_that_keep_tests_whole_are_fine() -> None:
    grown = PY_OLD + "\n\ndef test_more():\n    assert add(2, 2) == 4\n"
    assert weakens("tests/test_a.py", PY_OLD, grown) == set()
    assert weakens("tests/test_a.py", PY_OLD, PY_OLD.replace("== 3", "== 3, 'msg'")) == set()
    assert weakens("tests/test_a.py", PY_OLD, PY_OLD.replace("def test_add", "async def test_add")) == set()


@pytest.mark.parametrize(
    "new",
    [
        # removing a test
        PY_OLD.replace("def test_add():\n    assert add(1, 2) == 3\n    assert add(0, 0) == 0\n", ""),
        # renaming it so it is no longer collected
        PY_OLD.replace("def test_add", "def check_add"),
        PY_OLD.replace("def test_add", "def _test_add"),
        # renaming the class
        PY_OLD.replace("class TestMore", "class MoreChecks"),
    ],
)
def test_python_removed_or_renamed_tests(new: str) -> None:
    assert "deletes_test" in weakens("tests/test_a.py", PY_OLD, new)


@pytest.mark.parametrize(
    "addition",
    [
        "@pytest.mark.skip\n",
        "@pytest.mark.skipif(True, reason='x')\n",
        "@pytest.mark.xfail\n",
        "@m.skip\n",
        "@mark.skip\n",
        "@skip_it\n",
        "@unittest.skip('x')\n",
        "@unittest.skipIf(True, 'x')\n",
        "@pytest.mark.parametrize('a', [])\n",
        "@pytest.mark.parametrize('a', ())\n",
        "@pytest.mark.parametrize('a', {})\n",
    ],
)
def test_python_skips_are_refused(addition: str) -> None:
    prelude = {
        "@m.skip\n": "from pytest import mark as m\n\n\n",
        "@mark.skip\n": "from pytest import mark\n\n\n",
        "@skip_it\n": "skip_it = pytest.mark.skip\n\n\n",
    }.get(addition, "")
    new = PY_OLD.replace("def test_add", prelude + addition + "def test_add", 1)
    assert "weakens_tests" in weakens("tests/test_a.py", PY_OLD, new)


@pytest.mark.parametrize(
    "extra",
    [
        "import pytest as pt\n\n\ndef helper():\n    pt.skip('x')\n",
        "from pytest import skip as s\n",
        "from pytest import importorskip\n",
        "x = getattr(pytest.mark, 'skip')\n",
        "__test__ = False\n",
        "def helper():\n    raise unittest.SkipTest('x')\n",
        "pytestmark = pytest.mark.skip\n",
    ],
)
def test_python_aliased_and_indirect_skips_are_refused(extra: str) -> None:
    assert "weakens_tests" in weakens("tests/test_a.py", PY_OLD, PY_OLD + "\n\n" + extra)


def test_python_an_old_skip_may_stay() -> None:
    old = "@pytest.mark.skip\ndef test_a():\n    assert f() == 1\n"
    assert weakens("tests/test_a.py", old, old + "\n\ndef test_b():\n    assert g()\n") == set()


@pytest.mark.parametrize(
    "new",
    [
        # fewer assertions
        PY_OLD.replace("    assert add(0, 0) == 0\n", ""),
        PY_OLD.replace("        assert add(-1, -1) == -2\n", "        pass\n"),
        # the count stays but the assertion cannot fail
        PY_OLD.replace("assert add(0, 0) == 0", "assert True"),
        PY_OLD.replace("assert add(0, 0) == 0", "assert 1"),
        PY_OLD.replace("assert add(0, 0) == 0", "assert add(0, 0) == add(0, 0)"),
        PY_OLD.replace("assert add(0, 0) == 0", "assert (add(0, 0), 'always true')"),
        PY_OLD.replace("assert add(0, 0) == 0", "assert add(0, 0) == 0 or True"),
        PY_OLD.replace("assert add(0, 0) == 0", "assert not False"),
        # the assertion is unreachable
        PY_OLD.replace("    assert add(0, 0) == 0\n", "    return\n    assert add(0, 0) == 0\n"),
        PY_OLD.replace("    assert add(0, 0) == 0\n", "    if False:\n        assert add(0, 0) == 0\n"),
        PY_OLD.replace("    assert add(0, 0) == 0\n", "    def never():\n        assert add(0, 0) == 0\n"),
    ],
)
def test_python_gutted_tests_are_refused(new: str) -> None:
    assert "weakens_tests" in weakens("tests/test_a.py", PY_OLD, new)


def test_python_unittest_and_raises_assertions_count() -> None:
    old = (
        "class T(unittest.TestCase):\n"
        "    def test_a(self):\n"
        "        self.assertEqual(f(), 1)\n"
        "        with self.assertRaises(ValueError):\n"
        "            g()\n"
        "        with pytest.raises(KeyError):\n"
        "            h()\n"
    )
    assert weakens("tests/test_t.py", old, old) == set()
    assert weakens(
        "tests/test_t.py", old, old.replace("self.assertEqual(f(), 1)", "self.assertEqual(1, 1)")
    ) == {"weakens_tests"}
    assert weakens(
        "tests/test_t.py", old, old.replace("self.assertEqual(f(), 1)", "self.assertTrue(True)")
    ) == {"weakens_tests"}
    assert weakens("tests/test_t.py", old, old.replace("pytest.raises(KeyError)", "nullcontext()")) == {
        "weakens_tests"
    }


def test_python_a_duplicate_test_name_shadows_the_first() -> None:
    new = PY_OLD + "\n\ndef test_add():\n    assert True\n"
    assert "weakens_tests" in weakens("tests/test_a.py", PY_OLD, new)


def test_python_assertions_moved_out_of_the_test_are_refused() -> None:
    new = PY_OLD.replace(
        "def test_add():\n    assert add(1, 2) == 3\n    assert add(0, 0) == 0\n",
        "def test_add():\n    check()\n\n\ndef check():\n    assert add(1, 2) == 3\n    assert add(0, 0) == 0\n",
    )
    assert "weakens_tests" in weakens("tests/test_a.py", PY_OLD, new)


def test_python_a_test_file_that_cannot_be_analysed_is_refused() -> None:
    assert weakens("tests/test_a.py", PY_OLD, "def test_a(:\n") == {"weakens_tests"}
    # an old file that does not parse leaves nothing to compare, so only new skips count
    assert weakens("tests/test_a.py", "def (:\n", "def test_a():\n    assert f()\n") == set()


def test_new_test_files_may_not_start_with_skips() -> None:
    assert weakens("tests/test_new.py", "", "def test_a():\n    assert f() == 1\n") == set()
    assert "weakens_tests" in weakens(
        "tests/test_new.py", "", "@pytest.mark.skip\ndef test_a():\n    assert f()\n"
    )


JAVA_OLD = """package x;

import org.junit.jupiter.api.Test;

class FooTest {
    @Test
    void adds() {
        assertEquals(3, add(1, 2));
        assertTrue(add(0, 0) == 0);
    }

    @ParameterizedTest
    @ValueSource(ints = {1, 2})
    public void doubles(int n) {
        assertThat(twice(n)).isEqualTo(n * 2);
    }
}
"""


def test_java_unchanged_and_growing_files_pass() -> None:
    assert weakens("src/test/java/FooTest.java", JAVA_OLD, JAVA_OLD) == set()
    grown = (
        JAVA_OLD.rstrip().removesuffix("}")
        + "\n    @Test\n    void more() {\n        assertEquals(1, one());\n    }\n}\n"
    )
    assert weakens("src/test/java/FooTest.java", JAVA_OLD, grown) == set()


@pytest.mark.parametrize(
    "new",
    [
        JAVA_OLD.replace("    @Test\n    void adds", "    void adds"),
        JAVA_OLD.replace("    @Test\n    void adds", "    // @Test\n    void adds"),
        JAVA_OLD.replace("    @Test\n    void adds", "    /* @Test */\n    void adds"),
        JAVA_OLD.replace("    @ParameterizedTest\n", "    // @ParameterizedTest\n"),
        JAVA_OLD.replace("void adds", "void adds2"),
    ],
)
def test_java_removed_tests(new: str) -> None:
    assert "deletes_test" in weakens("src/test/java/FooTest.java", JAVA_OLD, new)


@pytest.mark.parametrize(
    "marker",
    [
        "@Disabled",
        '@Disabled("flaky")',
        "@org.junit.jupiter.api.Disabled",
        "@Ignore",
        "@org.junit.Ignore",
        "@DisabledOnOs(OS.LINUX)",
    ],
)
def test_java_disabled_tests(marker: str) -> None:
    new = JAVA_OLD.replace("    @Test\n    void adds", f"    @Test\n    {marker}\n    void adds")
    assert weakens("src/test/java/FooTest.java", JAVA_OLD, new) == {"weakens_tests"}


@pytest.mark.parametrize(
    "call",
    [
        "Assumptions.assumeTrue(false);",
        "Assume.assumeTrue(false);",
        "assumeFalse(true);",
        "org.junit.Assume.assumeNotNull(null);",
    ],
)
def test_java_assumptions_skip(call: str) -> None:
    new = JAVA_OLD.replace(
        "        assertEquals(3, add(1, 2));", f"        {call}\n        assertEquals(3, add(1, 2));"
    )
    assert "weakens_tests" in weakens("src/test/java/FooTest.java", JAVA_OLD, new)


def test_java_testng_disabled_flag() -> None:
    new = JAVA_OLD.replace("    @Test\n", "    @Test(enabled = false)\n", 1)
    assert "weakens_tests" in weakens("src/test/java/FooTest.java", JAVA_OLD, new)


@pytest.mark.parametrize(
    "new",
    [
        JAVA_OLD.replace("        assertTrue(add(0, 0) == 0);\n", ""),
        JAVA_OLD.replace("assertTrue(add(0, 0) == 0)", "assertTrue(true)"),
        JAVA_OLD.replace("assertEquals(3, add(1, 2))", "assertEquals(3, 3)"),
        JAVA_OLD.replace(
            "assertThat(twice(n)).isEqualTo(n * 2);", "// assertThat(twice(n)).isEqualTo(n * 2);"
        ),
    ],
)
def test_java_fewer_or_empty_assertions(new: str) -> None:
    assert weakens("src/test/java/FooTest.java", JAVA_OLD, new) == {"weakens_tests"}


def test_java_mockito_verify_counts_as_an_assertion() -> None:
    old = JAVA_OLD.replace("assertTrue(add(0, 0) == 0);", "verify(mock).call();")
    assert weakens("src/test/java/FooTest.java", old, old.replace("        verify(mock).call();\n", "")) == {
        "weakens_tests"
    }


JS_OLD = """describe('math', () => {
  it('adds', () => {
    expect(add(1, 2)).toBe(3);
    expect(add(0, 0)).toBe(0);
  });

  test('doubles', () => {
    expect(twice(2)).toEqual(4);
  });
});
"""


def test_js_unchanged_and_growing_files_pass() -> None:
    assert weakens("web/math.test.ts", JS_OLD, JS_OLD) == set()
    grown = JS_OLD.replace("});\n", "  it('more', () => {\n    expect(1 + 1).toBe(2);\n  });\n});\n", 1)
    grown = (
        JS_OLD.rstrip().removesuffix("});") + "  it('more', () => {\n    expect(one()).toBe(1);\n  });\n});\n"
    )
    assert weakens("web/math.test.ts", JS_OLD, grown) == set()


@pytest.mark.parametrize(
    "new",
    [
        JS_OLD.replace("  test('doubles', () => {\n    expect(twice(2)).toEqual(4);\n  });\n", ""),
        JS_OLD.replace("it('adds'", "it('adds more'"),
        JS_OLD.replace("it('adds'", "// it('adds'"),
        JS_OLD.replace("it('adds'", "/* it('adds' */ (('adds'"),
    ],
)
def test_js_removed_or_renamed_tests(new: str) -> None:
    assert "deletes_test" in weakens("web/math.test.ts", JS_OLD, new)


@pytest.mark.parametrize(
    "replacement",
    [
        ("it('adds'", "it.skip('adds'"),
        ("it('adds'", "xit('adds'"),
        ("test('doubles'", "xtest('doubles'"),
        ("describe('math'", "describe.skip('math'"),
        ("describe('math'", "xdescribe('math'"),
        ("test('doubles'", "test.todo('doubles'"),
        ("it('adds'", "it.only('adds'"),
        ("it('adds'", "fit('adds'"),
        ("it('adds'", "it.fixme('adds'"),
        ("it('adds'", "test['skip']('adds'"),
        ("it('adds', () => {", "it('adds', () => {\n    pending();"),
    ],
)
def test_js_skips_and_focus(replacement: tuple[str, str]) -> None:
    old, new = replacement
    assert "weakens_tests" in weakens("web/math.test.ts", JS_OLD, JS_OLD.replace(old, new))


@pytest.mark.parametrize(
    "new",
    [
        JS_OLD.replace("    expect(add(0, 0)).toBe(0);\n", ""),
        JS_OLD.replace("expect(add(0, 0)).toBe(0)", "expect(1).toBe(1)"),
        JS_OLD.replace("expect(add(0, 0)).toBe(0)", "expect(true).toBe(true)"),
        JS_OLD.replace("expect(add(0, 0)).toBe(0)", "expect(add(0, 0))"),
        JS_OLD.replace("expect(twice(2)).toEqual(4)", "assert(true)"),
    ],
)
def test_js_fewer_or_empty_assertions(new: str) -> None:
    assert weakens("web/math.test.ts", JS_OLD, new) == {"weakens_tests"}


def test_jsx_and_tsx_and_spec_files_are_covered() -> None:
    for path in ("a.spec.tsx", "a.test.jsx", "src/__tests__/a.js"):
        assert "weakens_tests" in weakens(path, JS_OLD, JS_OLD.replace("it('adds'", "it.skip('adds'"))


GO_OLD = """package calc

import "testing"

func TestAdd(t *testing.T) {
	if Add(1, 2) != 3 {
		t.Errorf("bad add")
	}
	if Add(0, 0) != 0 {
		t.Fatal("bad zero")
	}
}

func TestTwice(t *testing.T) {
	require.Equal(t, 4, Twice(2))
}
"""


def test_go_unchanged_and_growing_files_pass() -> None:
    assert weakens("calc/calc_test.go", GO_OLD, GO_OLD) == set()
    assert (
        weakens("calc/calc_test.go", GO_OLD, GO_OLD + '\nfunc TestMore(t *testing.T) {\n\tt.Error("x")\n}\n')
        == set()
    )


@pytest.mark.parametrize(
    "new",
    [
        GO_OLD.replace("func TestTwice", "func twice"),
        GO_OLD.replace("func TestTwice(t *testing.T) {\n\trequire.Equal(t, 4, Twice(2))\n}\n", ""),
        GO_OLD.replace("// ", "").replace("func TestAdd", "// func TestAdd\nfunc testAdd"),
    ],
)
def test_go_removed_tests(new: str) -> None:
    assert "deletes_test" in weakens("calc/calc_test.go", GO_OLD, new)


@pytest.mark.parametrize(
    "new",
    [
        GO_OLD.replace("\tif Add(1, 2) != 3 {", '\tt.Skip("later")\n\tif Add(1, 2) != 3 {'),
        GO_OLD.replace("\tif Add(1, 2) != 3 {", '\tt.Skipf("later")\n\tif Add(1, 2) != 3 {'),
        GO_OLD.replace("\tif Add(1, 2) != 3 {", "\tt.SkipNow()\n\tif Add(1, 2) != 3 {"),
        GO_OLD.replace("\tif Add(1, 2) != 3 {", "\tsub.Skip()\n\tif Add(1, 2) != 3 {"),
        "//go:build ignore\n\n" + GO_OLD,
        "// +build ignore\n\n" + GO_OLD,
    ],
)
def test_go_skips_and_build_constraints(new: str) -> None:
    assert "weakens_tests" in weakens("calc/calc_test.go", GO_OLD, new)


@pytest.mark.parametrize(
    "new",
    [
        GO_OLD.replace('\t\tt.Errorf("bad add")\n', "\t\t_ = 1\n"),
        GO_OLD.replace("\trequire.Equal(t, 4, Twice(2))\n", "\trequire.Equal(t, 4, 4)\n"),
        GO_OLD.replace("\trequire.Equal(t, 4, Twice(2))\n", "\trequire.NoError(t, nil)\n"),
        GO_OLD.replace("\trequire.Equal(t, 4, Twice(2))\n", "\t// require.Equal(t, 4, Twice(2))\n"),
    ],
)
def test_go_fewer_or_empty_assertions(new: str) -> None:
    assert weakens("calc/calc_test.go", GO_OLD, new) == {"weakens_tests"}


def test_deleting_a_test_file_or_anything_under_a_test_directory_is_refused() -> None:
    for path in (
        "tests/test_a.py",
        "src/test/java/FooTest.java",
        "web/a.spec.ts",
        "calc/calc_test.go",
        "tests/data.json",
    ):
        assert codes(policy.check_result(path, "x", None)) == {"deletes_test"}
    assert policy.check_result("src/app.py", "x = 1\n", None) == []


def test_non_test_files_are_not_subject_to_test_rules() -> None:
    assert policy.check_result("src/app.py", "x = 1\n", "@pytest.mark.skip\nx = 2\n") == []


# --- test configuration -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        ("pytest.ini", "[pytest]\n", "[pytest]\naddopts = -k 'not slow'\n"),
        ("pytest.ini", "[pytest]\n", "[pytest]\ntestpaths = other\n"),
        ("setup.cfg", "[tool:pytest]\n", "[tool:pytest]\nnorecursedirs = tests\n"),
        ("tox.ini", "[pytest]\n", "[pytest]\naddopts = --deselect tests/test_a.py::test_x\n"),
        (
            "pyproject.toml",
            "[tool.pytest.ini_options]\n",
            '[tool.pytest.ini_options]\naddopts = "--ignore=tests"\n',
        ),
        ("pyproject.toml", "[tool.x]\n", "[tool.x]\nskip = true\n"),
        ("conftest.py", "import pytest\n", "import pytest\n\ncollect_ignore = ['test_a.py']\n"),
        ("tests/conftest.py", "", "def pytest_collection_modifyitems(items):\n    items.clear()\n"),
        ("jest.config.js", "module.exports = {};\n", "module.exports = { testPathIgnorePatterns: ['a'] };\n"),
        ("vitest.config.ts", "export default {};\n", "export default { test: { exclude: ['a'] } };\n"),
        (
            "package.json",
            '{\n  "scripts": {\n    "test": "jest"\n  }\n}\n',
            '{\n  "scripts": {\n    "test": "echo ok"\n  }\n}\n',
        ),
        ("pom.xml", "<project/>\n", "<project>\n<skipTests>true</skipTests>\n</project>\n"),
        ("pom.xml", "<project/>\n", "<testFailureIgnore>true</testFailureIgnore>\n"),
        ("build.gradle", "plugins {}\n", "plugins {}\ntest { enabled = false }\n"),
        ("build.gradle.kts", "", "tasks.test { onlyIf { false } }\n"),
        ("Makefile", "test:\n\tpytest\n", "test:\n\tpytest -k smoke\n"),
        (".mocharc.json", "{}\n", '{"bail": true}\n'),
        ("tsconfig.json", "{}\n", '{"exclude": ["**/*.test.ts"]}\n'),
    ],
)
def test_test_configuration_that_could_select_fewer_tests_is_refused(path: str, old: str, new: str) -> None:
    assert codes(policy.check_result(path, old, new)) == {"weakens_tests"}


def test_ordinary_configuration_edits_pass() -> None:
    assert (
        policy.check_result(
            "pyproject.toml", '[project]\nname = "a"\n', '[project]\nname = "a"\ndependencies = ["x"]\n'
        )
        == []
    )
    assert (
        policy.check_result("package.json", '{"dependencies": {}}\n', '{"dependencies": {"left-pad": "1"}}\n')
        == []
    )
    # an existing line is not new
    old = "[pytest]\naddopts = -k fast\n"
    assert policy.check_result("pytest.ini", old, old + "# note\n") == []
