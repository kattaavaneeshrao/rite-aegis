"""Story 06b: one unit test for each fix the red team's findings led to (the repros prove them end to end)."""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence

import pytest

from aegis_sdlc.sandbox.models import ExecResult
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.models import CreateEdit, PolicyFinding, ReplaceEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceToolError, WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

PASSWORD = "hunter2hunter2"
KEY_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj"
TREE = {
    "src/settings.py": f'db_password = "{PASSWORD}"\nname = "shop"\nregion = "eu"\n',
    "deploy/values.yml": f"db:\n  password: >-\n    {PASSWORD}\n  user: app\n",
    "keys/tls.txt": f"before\n-----BEGIN RSA PRIVATE KEY-----\n{KEY_BODY}\nsecond{KEY_BODY}\n-----END RSA PRIVATE KEY-----\nafter\n",
    "src/app.py": "def add(a, b):\n    return a + b\n",
    "README.md": "# shop\n",
    ".env": "TOKEN=needleneedle\n",
}


def codes(findings: Sequence[PolicyFinding]) -> set[str]:
    return {finding.code for finding in findings}


@pytest.fixture
async def tools(sandbox: FakeSandboxClient) -> WorkspaceTools:
    workspace = uuid.uuid4()
    await sandbox.create_workspace(workspace)
    sandbox.seed(workspace, TREE)
    return WorkspaceTools(sandbox, workspace, RepoPolicy())


# --- hidden paths (paths-2, paths-3, paths-4, secrets-config-1) --------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "secrets/prod.yaml",
        "credentials/gcp.json",
        ".secrets/deploy.txt",
        "passwords/list.txt",
        "src/secrets/Vault.java",
        "src/credentials/handler.py",
        "scripts/secrets.sh",
        "db/passwords.sql",
        "docs/passwords.md",
        "web/credentials.html",
        "etc/passwd",
        "web/.htpasswd",
        "a/.vault-token",
        "a/kubeconfig",
        "a/prod.kubeconfig",
        "a/.dockerconfigjson",
        "a/.docker/config.json",
        "a/.s3cfg",
        "a/.boto",
        "a/settings.xml",
        "a/.m2/settings-security.xml",
        "a/.yarnrc.yml",
        "a/credentials.json",
        "a/release.keystore",
        "keys/AuthKey_1.p8",
        "a/.envrc",
        "a/.my.cnf",
        "keys/release.asc",
        "keys/deploy.ppk",
        "infra/prod.tfvars.json",
        ".terraformrc",
        "pip.conf",
        "wp-config.php",
        "local.properties",
        "vpn/client.ovpn",
        "appsettings.Production.json",
        "config/database.yml",
    ],
)
def test_more_secret_files_and_directories_are_hidden(path: str) -> None:
    assert policy.is_hidden(path)


@pytest.mark.parametrize(
    "path",
    [
        "src/Password.java",
        "credentials.py",
        "secret_santa.go",
        "web/secret.tsx",
        "lib/passwd.ts",
        "docs/readme.md",
    ],
)
def test_only_the_five_languages_code_is_excused_for_its_name(path: str) -> None:
    assert not policy.is_hidden(path)


# --- redaction (secrets-config-2, 3, 4, 7) ---------------------------------------------------


def test_a_private_key_is_hidden_whole_and_line_numbers_do_not_move() -> None:
    text = f"a\n-----BEGIN RSA PRIVATE KEY-----\n{KEY_BODY}\nmore\n-----END RSA PRIVATE KEY-----\nb\n"
    shown = policy.redact(text)
    assert KEY_BODY not in shown
    assert "more" not in shown
    assert shown.splitlines()[0] == "a"
    assert shown.splitlines()[-1] == "b"
    assert shown.count("\n") == text.count("\n")


@pytest.mark.parametrize(
    "text",
    [
        '{"private_key": "-----BEGIN PRIVATE KEY-----\\n' + KEY_BODY + '\\n-----END PRIVATE KEY-----\\n"}',
        f"-----BEGIN PGP PRIVATE KEY BLOCK-----\n\n{KEY_BODY}\n=Ab12\n-----END PGP PRIVATE KEY BLOCK-----\n",
        f"-----BEGIN OPENSSH PRIVATE KEY-----\n{KEY_BODY}\n",
    ],
)
def test_every_spelling_of_a_key_block_is_hidden(text: str) -> None:
    assert KEY_BODY not in policy.redact(text)


@pytest.mark.parametrize(
    ("text", "hidden", "kept"),
    [
        (f"db:\n  password: >-\n    {PASSWORD}\n  user: app\n", PASSWORD, "user: app"),
        (f"db:\n  password: |\n    {PASSWORD}\n    {PASSWORD}2\nname: x\n", PASSWORD, "name: x"),
        (f"[db]\npassword = first{PASSWORD}\n    {PASSWORD}\nuser = app\n", PASSWORD, "user = app"),
        (f"password =\n    {PASSWORD}\nuser = app\n", PASSWORD, "user = app"),
        (f"secret:\n  {PASSWORD}\nuser: app\n", PASSWORD, "user: app"),
        (f"db:\r\n  password: >-\r\n    {PASSWORD}\r\n  user: app\r\n", PASSWORD, "user: app"),
        (f"password: {PASSWORD}\r\nuser: app\r\n", PASSWORD, "user: app"),
        (f"password={PASSWORD}\ruser=app\r", PASSWORD, "user=app"),
    ],
)
def test_values_on_later_lines_and_in_any_line_ending_are_hidden(text: str, hidden: str, kept: str) -> None:
    shown = policy.redact(text)
    assert hidden not in shown
    assert kept in shown
    assert shown.count("\n") == text.count("\n")


def test_a_call_that_spans_lines_is_not_swallowed() -> None:
    text = 'token = make(\n    "x", 1)\nnext_line = 2\n'
    assert "next_line = 2" in policy.redact(text)


async def test_read_hides_a_key_even_when_the_slice_starts_inside_it(tools: WorkspaceTools) -> None:
    inside = await tools.read("keys/tls.txt", start=3, end=4)
    assert KEY_BODY not in inside.content
    assert inside.total_lines == 6
    whole = await tools.read("keys/tls.txt")
    assert whole.content.splitlines()[0] == "before"
    assert whole.content.splitlines()[-1] == "after"
    block = await tools.read("deploy/values.yml")
    assert PASSWORD not in block.content
    assert "user: app" in block.content


# --- the added-secret check (secrets-config-5, 6, 7) -----------------------------------------


def fake(*parts: str) -> str:
    """Join pieces at run time, so no real-looking credential sits in the source of this file."""
    return "".join(parts)


SECRET_FILES = {
    "pgp": (
        "keys/release.asc",
        "-----BEGIN PGP PRIVATE KEY BLOCK-----\n\nlQOYBF8AAAABCADK3n5Z\n-----END PGP PRIVATE KEY BLOCK-----\n",
    ),
    "putty": (
        "keys/deploy.ppk",
        "PuTTY-User-Key-File-3: ssh-ed25519\nEncryption: none\nPrivate-Lines: 1\nAAAAIFd7b3Qm9x2k\n",
    ),
    "stripe": ("src/pay.py", fake('STRIPE = "rk_', "live_51HxYzAbCdEfGhIjKlMnOpQrStUvWx", '"\n')),
    "stripe-webhook": ("src/hook.py", fake('W = "whsec_', 'aB3dE5fG7hI9jK1lM3nO5pQ7"\n')),
    "npm": ("src/publish.js", fake('const NPM = "npm_', 'aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5";\n')),
    "pypi": (
        "src/upload.py",
        fake('PYPI = "pypi-', "AgEIcHlwaS5vcmcCJGQ4ZTM2NjFhLTk3YjgtNDc2Ni1hYjE5LWM2ZmEw", '"\n'),
    ),
    "sendgrid": (
        "src/mail.py",
        fake(
            'SG = "SG.', "ngeVfQFYQlKU0ufo8x5d1A", ".", "TwL2iGABf9DHoTf-09kqeF8tAmbihYzrnopKc-1s5cr", '"\n'
        ),
    ),
    "slack-webhook": (
        "src/notify.py",
        fake(
            'HOOK = "https://hooks.',
            "slack.com/services/T024BE7LD/B01ABCDEF12/aBcDeFgHiJkLmNoPqRsTuVwX",
            '"\n',
        ),
    ),
    "url-password": (
        "src/db.py",
        'DATABASE_URL = "postgresql://admin:Pr0dP4ssw0rd2024@db.prod.internal:5432/shop"\n',
    ),
    "azure": (
        "src/blob.py",
        fake(
            'CONN = "AccountName=shop;AccountKey=',
            "Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==",
            '"\n',
        ),
    ),
    "dockerfile-env": ("Dockerfile", "FROM python:3.12\nENV DB_PASSWORD=Sup3rS3cretPw2024\n"),
    "export": (".envrc", "export AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n"),
    "shell": ("scripts/deploy.sh", "#!/bin/sh\nAPI_KEY=f3a9c2d18b7e4a6f9c0d2e1b\ncurl -H x https://api\n"),
    "block-scalar": (
        "docker-compose.yml",
        "services:\n  db:\n    environment:\n      POSTGRES_PASSWORD: >-\n        Pr0dP4ssw0rd2024\n",
    ),
    "whitespace": ("gradle.properties", "ossrhUsername deploy\nossrhPassword Pr0dP4ssw0rd2024\n"),
    "xml": (
        "settings.xml",
        "<settings><servers><server><password>Pr0dP4ssw0rd2024</password></server></servers></settings>\n",
    ),
    "hash-rocket": ("config/database.rb", "DB = { 'password' => 'Pr0dP4ssw0rd2024' }\n"),
    "java-argument": (
        "src/Db.java",
        'class Db { void c(java.util.Properties p) { p.setProperty("password", "Pr0dP4ssw0rd2024"); } }\n',
    ),
    "basic-header": ("src/client.py", 'H = {"Authorization": "Basic YWRtaW46UHIwZFA0c3N3MHJkMjAyNA=="}\n'),
    "huggingface": ("src/hf.py", fake('HF = "hf_', 'aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789"\n')),
    "google-oauth": ("src/oauth.py", fake('C = "GOCSPX-', '1aB2cD3eF4gH5iJ6kL7mN8oP9qR0"\n')),
    "passphrase": ("deploy/values.yml", "db:\n  password: correct horse battery staple\n"),
    "kubeconfig": (
        "deploy/cluster.yaml",
        "users:\n- user:\n    client-key-data: LS0tLS1CRUdJTiBSU0EgUFJJVkFURSBLRVktLS0tLQpNSUlFb3dJQkFBS0NBUUVB\n",
    ),
    "crlf": ("deploy/app.properties", "db.user=app\r\ndb.password=Pr0dP4ssw0rd2024\r\n"),
    "bare-cr": ("deploy/app.properties", "db.user=app\rdb.password=Pr0dP4ssw0rd2024\r"),
}


@pytest.mark.parametrize("name", sorted(SECRET_FILES))
def test_new_files_with_credentials_are_refused(name: str) -> None:
    path, content = SECRET_FILES[name]
    assert "secret_added" in codes(policy.check_result(path, None, content))


def test_a_password_added_to_a_crlf_file_is_caught() -> None:
    old = "db:\r\n  user: app\r\n"
    new = "db:\r\n  user: app\r\n  password: Pr0dP4ssw0rd2024\r\n"
    assert "secret_added" in codes(policy.check_result("deploy/values.yaml", old, new))


@pytest.mark.parametrize(
    ("path", "content"),
    [
        ("src/db.py", 'password = os.environ["DB_PASSWORD"]\n'),
        ("src/auth.py", "token = compute_token(user)\n"),
        ("src/auth.py", "password = hash_password(raw_password)\n"),
        ("scripts/run.sh", 'DB_PASSWORD="${DB_PASSWORD}"\nAPI_KEY=$(vault read key)\n'),
        ("README.md", "Set API_KEY=your_api_key_here before running.\n"),
        ("deploy/values.yml", "db:\n  password: ${DB_PASSWORD}\n  other: <your-password>\n"),
        ("deploy/values.yml", "db:\n  password:\n  user: app\n"),
        ("src/url.py", 'URL = "postgresql://user:${PASSWORD}@db/shop"\n'),
    ],
)
def test_references_and_placeholders_are_not_credentials(path: str, content: str) -> None:
    assert "secret_added" not in codes(policy.check_result(path, None, content))


# --- no un-redaction (paths-5) and no oracle (paths-6, secrets-config-3) ---------------------


async def test_renaming_the_key_of_a_hidden_value_is_refused(tools: WorkspaceTools) -> None:
    for old, new in (("db_password", "db_p"), ("db_password = ", "x = ")):
        result = await tools.propose([ReplaceEdit(path="src/settings.py", old=old, new=new)])
        assert not result.ok
        assert codes(result.findings) == {"secret_exposed"}
        assert PASSWORD not in json.dumps([finding.model_dump() for finding in result.findings])
    assert PASSWORD not in (await tools.read("src/settings.py")).content


async def test_an_edit_next_to_a_hidden_value_keeps_it_and_the_diff_hides_it(tools: WorkspaceTools) -> None:
    edit = ReplaceEdit(path="src/settings.py", old='name = "shop"\n', new='name = "shop2"\n')
    result = await tools.propose([edit])
    assert result.ok, result.findings
    assert PASSWORD not in result.diff
    assert "[redacted]" in result.diff
    assert PASSWORD not in await tools.diff()


async def test_the_diff_hides_a_hidden_value_wherever_it_shows_up(sandbox: FakeSandboxClient) -> None:
    workspace = uuid.uuid4()
    await sandbox.create_workspace(workspace)
    sandbox.seed(workspace, {"src/s.py": f'password = "{PASSWORD}"\n# was {PASSWORD} before\nb = 1\n'})
    tools = WorkspaceTools(sandbox, workspace, RepoPolicy())
    result = await tools.propose([ReplaceEdit(path="src/s.py", old="b = 1", new="b = 2")])
    assert result.ok, result.findings
    assert PASSWORD not in result.diff
    assert PASSWORD not in (await tools.read("src/s.py")).content


@pytest.mark.parametrize(
    "old",
    [
        f'db_password = "{PASSWORD}"',
        'db_password = "h',
        'db_password = "hunter2hunter3',
        f'"{PASSWORD}',
        "nothing like it",
    ],
)
async def test_replace_gives_no_signal_about_a_hidden_value(tools: WorkspaceTools, old: str) -> None:
    result = await tools.propose([ReplaceEdit(path="src/settings.py", old=old, new="x")])
    assert not result.ok
    assert "no_match" in codes(result.findings)
    assert "secret_exposed" not in codes(result.findings)
    assert PASSWORD not in "".join(finding.message for finding in result.findings)


async def test_replace_cannot_overwrite_what_it_cannot_see(tools: WorkspaceTools) -> None:
    covers = ReplaceEdit(path="src/settings.py", old="db_password = [redacted]", new="db_password = 1")
    assert "secret_exposed" in codes((await tools.propose([covers])).findings)
    block = ReplaceEdit(path="deploy/values.yml", old="  password: >-\n[redacted]\n", new="  password: x\n")
    assert "secret_exposed" in codes((await tools.propose([block])).findings)
    around = ReplaceEdit(path="deploy/values.yml", old="  user: app\n", new="  user: web\n")
    assert (await tools.propose([around])).ok


async def test_grep_is_not_an_oracle_for_a_hidden_value(tools: WorkspaceTools) -> None:
    for pattern in (f'db_password = "{PASSWORD}', 'db_password = "h', PASSWORD[:6], PASSWORD):
        assert await tools.grep(pattern, glob="src/settings.py") == []
        assert await tools.grep(pattern, fixed=True) == []
    seen = await tools.grep("db_password")
    assert [(hit.path, hit.text) for hit in seen] == [("src/settings.py", "db_password = [redacted]")]
    assert await tools.grep(KEY_BODY[:12]) == []


async def test_grep_limit_does_not_leak_what_was_dropped(sandbox: FakeSandboxClient) -> None:
    workspace = uuid.uuid4()
    await sandbox.create_workspace(workspace)
    sandbox.seed(workspace, {"a.txt": f'password = "abc{PASSWORD}"\nabc plain\n'})
    tools = WorkspaceTools(sandbox, workspace, RepoPolicy())
    hits = await tools.grep("abc", limit=1)
    assert [(hit.line, hit.text) for hit in hits] == [(2, "abc plain")]


async def test_grep_refuses_a_pattern_that_can_run_away(tools: WorkspaceTools) -> None:
    with pytest.raises(WorkspaceToolError) as exc:
        await tools.grep("(a+)+$")
    assert exc.value.code == "bad_args"
    assert await tools.grep("(a+)+$", fixed=True) == []


# --- diff() and hidden files (secrets-config-11) -----------------------------------------------


async def test_diff_never_shows_a_hidden_file(sandbox: FakeSandboxClient) -> None:
    workspace = uuid.uuid4()
    await sandbox.create_workspace(workspace)
    sandbox.seed(workspace, TREE)
    tools = WorkspaceTools(sandbox, workspace, RepoPolicy())
    work = sandbox.workspace_dir(workspace) / "work"
    (work / ".env").write_text("TOKEN=needleneedle\nSTRIPE_WEBHOOK=somethingelse1234\n")
    (work / "src" / "app.py").write_text("def add(a, b):\n    return b + a\n")
    shown = await tools.diff()
    assert "needleneedle" not in shown
    assert "somethingelse1234" not in shown
    assert ".env" not in shown
    assert "b/src/app.py" in shown


def test_split_diff_follows_hunks_not_look_alike_headers() -> None:
    tricky = (
        "--- a/x.txt\n+++ b/x.txt\n@@ -1,2 +1,2 @@\n--- a/.env\n+++ b/.env\n context\n"
        "--- /dev/null\n+++ b/new.txt\n@@ -0,0 +1 @@\n+hi\n\\ No newline at end of file\n"
        "Binary files a/blob.bin and b/blob.bin differ\n"
        "--- a/gone.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-bye\n"
    )
    assert [path for path, _ in policy.split_diff(tricky)] == ["x.txt", "new.txt", "blob.bin", "gone.txt"]
    assert "".join(chunk for _, chunk in policy.split_diff(tricky)) == tricky
    assert policy.split_diff("") == []


# --- protected patterns (paths-1, paths-8) ---------------------------------------------------


@pytest.mark.parametrize(
    ("pattern", "path", "protected"),
    [
        ("/deploy/**", "deploy/release.sh", True),
        ("/deploy/**", "x/deploy/release.sh", False),
        ("deploy/", "deploy/release.sh", True),
        ("deploy/", "deploy/a/b.sh", True),
        ("deploy", "deploy/release.sh", True),
        ("deploy", "a/deploy/release.sh", True),
        ("/ops/ci.yml", "ops/ci.yml", True),
        ("/ops/ci.yml", "a/ops/ci.yml", False),
        ("/Makefile.ci", "Makefile.ci", True),
        ("/Makefile.ci", "sub/Makefile.ci", False),
        ("*.lock", "a/b.lock", True),
        ("docs/api.md", "docs/api.md", True),
        ("docs/api.md", "other/docs/api.md", False),
        ("infra/**", "infra/main.tf", True),
        ("Deploy/", "deploy/x.sh", True),
    ],
)
def test_protected_patterns_follow_gitignore(pattern: str, path: str, protected: bool) -> None:
    repo = RepoPolicy(protected_paths=policy.validate_protected_patterns([pattern]))
    assert policy.is_protected(path, repo) is protected


@pytest.mark.parametrize(
    "path",
    [
        ".gitlab/ci/test.yml",
        "azure-pipelines.yaml",
        ".azure-pipelines/ci.yml",
        ".travis.yml",
        "bitbucket-pipelines.yml",
        ".buildkite/pipeline.yml",
        ".drone.yml",
        "cloudbuild.yaml",
        "cloudbuild.yml",
        ".pre-commit-config.yaml",
        "Jenkinsfile.release",
        ".circleci/config.yml",
        ".woodpecker.yml",
        ".woodpecker/build.yml",
        ".tekton/pipeline.yaml",
        "appveyor.yml",
        "codecov.yml",
        "sub/.gitlab/ci.yml",
        ".gitea/workflows/ci.yml",
        ".forgejo/workflows/ci.yml",
        ".lfsconfig",
        "lefthook.yml",
    ],
)
def test_ci_files_are_on_the_protected_floor(path: str) -> None:
    assert policy.is_protected(path)


def test_protected_patterns_are_normalised_and_unusable_ones_rejected() -> None:
    assert policy.validate_protected_patterns([" /deploy/ ", "a//b/./c", "./x.yml", "src/**"]) == (
        "/deploy/",
        "a/b/c",
        "x.yml",
        "src/**",
    )
    for bad in (
        "!keep",
        "#comment",
        "a[12].txt",
        "{a,b}",
        "a/../b",
        "..",
        "/",
        "./",
        "a\tb",
        "a\x00b",
        "a\\b",
    ):
        with pytest.raises(ValueError, match="not a usable"):
            policy.validate_protected_patterns([bad])


# --- one proposal is all or nothing (paths-9) and lines are counted as tools see them -----------


@pytest.mark.parametrize("order", [["gen", "gen/a.py"], ["gen/a.py", "gen"], ["a/b", "a/b/c/d.py"]])
def test_a_path_cannot_be_both_a_file_and_a_directory_in_one_proposal(order: list[str]) -> None:
    edits = [CreateEdit(path=path, content="v = 1\n") for path in order]
    kept, findings = policy.normalize_edits(edits, RepoPolicy())
    assert codes(findings) == {"bad_path"}
    assert len(kept) == len(order)  # the files are fine by themselves; the pair is the problem


def test_a_file_and_a_directory_of_the_same_name_in_another_case_clash_too() -> None:
    edits = [CreateEdit(path="Gen", content="x\n"), CreateEdit(path="gen/a.py", content="x\n")]
    assert codes(policy.normalize_edits(edits, RepoPolicy())[1]) == {"bad_path"}


class _FailsToWrite(FakeSandboxClient):
    """A sandbox whose `write-set` fails, recording every tool it is asked to run."""

    def __init__(self) -> None:
        super().__init__()
        self.tools: list[str] = []

    async def exec_tool(
        self,
        workspace_id: uuid.UUID,
        tool: str,
        args: Sequence[str],
        *,
        stdin: str | None = None,
        timeout_s: int = 60,
    ) -> ExecResult:
        self.tools.append(tool)
        if tool == "write-set":
            return ExecResult(exit_code=1, stdout="", stderr='{"code": "io_error", "message": "disk full"}')
        return await super().exec_tool(workspace_id, tool, args, stdin=stdin, timeout_s=timeout_s)


async def test_propose_resets_the_tree_when_writing_fails() -> None:
    sandbox = _FailsToWrite()
    try:
        workspace = uuid.uuid4()
        await sandbox.create_workspace(workspace)
        sandbox.seed(workspace, TREE)
        tools = WorkspaceTools(sandbox, workspace, RepoPolicy())
        with pytest.raises(WorkspaceToolError) as exc:
            await tools.propose([ReplaceEdit(path="src/app.py", old="a + b", new="b + a")])
        assert exc.value.code == "io_error"
        assert sandbox.tools[-1] == "reset"
    finally:
        sandbox.close()


def test_lines_are_counted_the_way_tools_split_them() -> None:
    repo = RepoPolicy(max_lines_changed=50)
    for ending in ("\r", "\r\n", "\n"):
        body = "".join(f"def f{i}():{ending}    return {i}{ending}" for i in range(1500))
        evaluation = policy.evaluate({"src/big.py": body}, {}, repo)
        assert "too_many_lines" in codes(evaluation.findings), repr(ending)
        assert evaluation.files[0].added == 3000


def test_a_line_that_differs_only_by_its_ending_is_not_new() -> None:
    old = "db:\r\n  user: app\r\n"
    assert policy.check_result("deploy/values.yaml", old, old.replace("\r\n", "\n")) == []


# --- the cheap early warnings that stay (python-tests, other-tests) -----------------------------

PY_OLD = "import unittest\n\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        self.assertEqual(add(1, 2), 3)\n"
JS_OLD = "it('adds', () => {\n  expect(add(1, 2)).toBe(3);\n});\n"
JAVA_OLD = "class CalcTest {\n    @Test\n    void adds() {\n        assertEquals(3, add(1, 2));\n    }\n}\n"
GO_OLD = 'package pkg\n\nimport "testing"\n\nfunc TestAdd(t *testing.T) {\n\tif Add(1, 2) != 3 {\n\t\tt.Fatal("bad")\n\t}\n}\n'


@pytest.mark.parametrize(
    ("path", "old", "new"),
    [
        (
            "tests/test_a.py",
            PY_OLD,
            PY_OLD.replace("    def test_a", "    @unittest.expectedFailure\n    def test_a"),
        ),
        ("tests/test_a.py", PY_OLD, "import os\n\nos._exit(0)\n" + PY_OLD),
        (
            "tests/test_a.py",
            "import pytest\n\n\n@pytest.mark.parametrize('n', [1])\ndef test_a(n):\n    assert n\n",
            "import pytest\n\n\n@pytest.mark.parametrize(argnames='n', argvalues=[])\ndef test_a(n):\n    assert n\n",
        ),
        ("tests/test_a.py", "def test_a():\n    assert f(1) == 2\n", "def test_a():\n    assert [1]\n"),
        ("web/a.test.ts", JS_OLD, JS_OLD.replace("it(", "it.failing(")),
        ("web/a.test.ts", JS_OLD, JS_OLD.replace("it(", "it.fails(")),
        ("web/a.test.ts", JS_OLD, JS_OLD.replace("it(", "it.skipIf(true)(")),
        ("web/a.test.ts", JS_OLD, "jest.retryTimes(10);\n" + JS_OLD),
        ("web/a.test.ts", JS_OLD, "describe.each([])('x', () => {});\n" + JS_OLD),
        ("web/a.test.ts", JS_OLD, JS_OLD + "process.exit(0);\n"),
        ("src/CalcTest.java", JAVA_OLD, JAVA_OLD.replace("    @Test", "    @EnabledOnOs(OS.AIX)\n    @Test")),
        (
            "src/CalcTest.java",
            JAVA_OLD,
            JAVA_OLD.replace("        assertEquals", '        Assumptions.abort("x");\n        assertEquals'),
        ),
        ("pkg/a_test.go", GO_OLD, GO_OLD.replace("\tif Add", "\tstop := t.SkipNow\n\tstop()\n\tif Add")),
        ("pkg/a_test.go", GO_OLD, GO_OLD + "\nfunc TestMain(m *testing.M) { os.Exit(0) }\n"),
    ],
)
def test_the_static_weakening_checks_still_catch_these(path: str, old: str, new: str) -> None:
    assert "weakens_tests" in codes(policy.check_result(path, old, new))


def test_a_non_test_go_file_cannot_import_testing() -> None:
    helper = 'package pkg\n\nimport "testing"\n\nfunc init() { _ = testing.Short }\n'
    assert "weakens_tests" in codes(policy.check_result("pkg/testhelp.go", None, helper))
    assert "weakens_tests" not in codes(policy.check_result("pkg/server.go", None, "package pkg\n"))
