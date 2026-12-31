"""The sandboxd push path (story 08b): `POST /v1/workspaces/{id}/push`, `SandboxService._push`, against real git.

What really runs: the real `SandboxService._push` and the real endpoint (through `ASGITransport`), the real `git` binary
with exactly the argv and environment the service builds (including `timeout -s KILL`, `-c protocol.*`, `GIT_ASKPASS`
and the real `images/workspace/aegis-git-askpass` script), against a LOCAL BARE repository served over HTTP by
`git http-backend` on 127.0.0.1 with HTTP basic authentication. That server answers 401 until git, through the askpass
script, sends `x-access-token:<token>`, so the token can only have arrived by `GIT_ASKPASS`. No network, no GitHub.

What is not exercised (no container here): the workspace container itself (uid, read-only root, mounts, `/ws`, the
network policy and egress allow-list, the image's own git build) and GitHub's TLS and server-side rules. A fake runtime
(`LocalGit`) executes the argv locally, mapping `/ws/` to a temporary directory, the askpass path to a copy of the real
script, and `https://github.com/o/r` to the local server through the environment (`GIT_CONFIG_COUNT`, `insteadOf`).
"""

# ruff: noqa: S603, S607  (the tests run the system git on arguments they build themselves)

from __future__ import annotations

import base64
import os
import shutil
import stat
import subprocess
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr, ValidationError

from aegis_sdlc.core.config import SandboxdSettings
from aegis_sdlc.core.errors import AppError
from aegis_sdlc.sandbox.api import create_sandbox_app
from aegis_sdlc.sandbox.docker_ops import ExecOutcome
from aegis_sdlc.sandbox.models import PushRequest
from aegis_sdlc.sandbox.service import SandboxService
from tests.fakes.docker import FakeRuntime

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed in this image")

SANDBOX_TOKEN = "unit-test-sandbox-token"
TOKEN = "ghs_PUSHTESTSECRETTOKEN0123456789"
ASKPASS = "/usr/local/bin/aegis-git-askpass"
ASKPASS_SOURCE = Path(__file__).resolve().parents[2] / "images" / "workspace" / "aegis-git-askpass"
URL = "https://github.com/o/r"
BRANCH = "aegis/inc-1-abc"
IMAGES = {"workspace": "sdlc-workspace:test", "python": "python:3.12.16-slim-trixie"}
IDENT = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
CLEAN_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0"}


def git(cwd: Path, *args: str) -> str:
    """Plain git for test setup and inspection (never the service's path)."""
    env = {"PATH": os.environ["PATH"], "HOME": str(cwd), **CLEAN_ENV}
    done = subprocess.run(
        ["git", *IDENT, *args], cwd=cwd, env=env, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, f"git {args}: {done.stderr}"
    return done.stdout.strip()


# ---- a git server with authentication ---------------------------------------------------------


class GitServer(ThreadingHTTPServer):
    """`git http-backend` behind HTTP basic authentication; remembers how each request authenticated."""

    def __init__(self, root: Path, token: str) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.root = root
        self.expected = "Basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()
        self.auth: list[str] = []
        self.requests: list[str] = []

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"


class _Handler(BaseHTTPRequestHandler):
    server: GitServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def _serve(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        self.server.requests.append(f"{self.command} {self.path}")
        header = self.headers.get("Authorization")
        if header != self.server.expected:
            self.server.auth.append("anonymous" if header is None else "wrong")
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="git"')
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.server.auth.append("ok")
        path, _, query = self.path.partition("?")
        env = {
            "PATH": os.environ["PATH"],
            "GIT_PROJECT_ROOT": str(self.server.root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "REQUEST_METHOD": self.command,
            "PATH_INFO": path,
            "QUERY_STRING": query,
            "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_USER": "x-access-token",
            "REMOTE_ADDR": "127.0.0.1",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.receivepack",
            "GIT_CONFIG_VALUE_0": "true",
            **CLEAN_ENV,
        }
        for source, key in (
            ("Content-Encoding", "HTTP_CONTENT_ENCODING"),
            ("Git-Protocol", "HTTP_GIT_PROTOCOL"),
        ):
            if self.headers.get(source):
                env[key] = self.headers[source] or ""
        done = subprocess.run(["git", "http-backend"], input=body, env=env, capture_output=True, check=False)
        head, _, payload = done.stdout.partition(b"\r\n\r\n")
        status = 200
        headers: list[tuple[str, str]] = []
        for line in head.decode().split("\r\n"):
            name, _, value = line.partition(": ")
            if name == "Status":
                status = int(value.split()[0])
            elif name:
                headers.append((name, value))
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = _serve
    do_POST = _serve


# ---- a runtime that runs the service's argv for real ------------------------------------------


@dataclass
class Call:
    argv: list[str]
    env: dict[str, str]


@dataclass
class LocalGit:
    """`ContainerRuntime.exec_argv` as a local subprocess: `/ws/...` maps to `root`, the askpass path to the real script."""

    root: Path
    askpass: Path
    server: GitServer
    calls: list[Call] = field(default_factory=list)
    before_push: Callable[[], None] | None = None

    def _path(self, value: str) -> str:
        if value == ASKPASS:
            return str(self.askpass)
        return f"{self.root}/{value[4:]}" if value.startswith("/ws/") else value

    def __call__(
        self, name: str, argv: Sequence[str], stdin: bytes | None, env: Mapping[str, str]
    ) -> ExecOutcome:
        self.calls.append(Call(list(argv), dict(env)))
        if "push" in argv and self.before_push is not None:
            self.before_push()
        real_env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.root / ".home"),
            "LANG": "C",
            **CLEAN_ENV,
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": f"url.{self.server.base}/o/r.insteadOf",
            "GIT_CONFIG_VALUE_0": URL,
            "GIT_CONFIG_KEY_1": "protocol.http.allow",
            "GIT_CONFIG_VALUE_1": "always",
            **{key: self._path(value) for key, value in env.items()},
        }
        done = subprocess.run(
            [self._path(part) for part in argv], env=real_env, capture_output=True, timeout=120, check=False
        )
        return ExecOutcome(done.returncode, done.stdout, done.stderr)

    def pushes(self) -> list[Call]:
        return [c for c in self.calls if "push" in c.argv]


# ---- the scene ---------------------------------------------------------------------------------


@dataclass
class Scene:
    root: Path
    work: Path
    bare: Path
    base: str
    runtime: FakeRuntime
    local: LocalGit
    server: GitServer
    app: FastAPI
    workspace_id: uuid.UUID

    def request(self, **changes: object) -> dict[str, object]:
        fields: dict[str, object] = {
            "url": URL,
            "branch": BRANCH,
            "base_commit": self.base,
            "paths": ["a.txt"],
            "message": "Fix a",
            "author_name": "Aegis SDLC",
            "author_email": "aegis-sdlc@users.noreply.github.com",
            "token": TOKEN,
        }
        fields.update(changes)
        return fields

    async def push(self, **changes: object) -> httpx.Response:
        body = self.request(**changes)
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://sandboxd.test",
            headers={"Authorization": f"Bearer {SANDBOX_TOKEN}"},
        ) as http:
            return await http.post(f"/v1/workspaces/{self.workspace_id}/push", json=body)

    def remote_tip(self, branch: str = BRANCH) -> str | None:
        out = git(self.bare, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")
        return out or None

    def remote_files(self, commit: str) -> dict[str, str]:
        names = git(self.bare, "ls-tree", "-r", "--name-only", commit).splitlines()
        return {name: git(self.bare, "show", f"{commit}:{name}") for name in names}

    def competing_commit(self, branch: str, text: str) -> str:
        """Someone else puts a commit on a branch of the remote (a clone, a commit, a plain file-path push)."""
        clone = self.root / f"clone-{uuid.uuid4().hex[:6]}"
        git(self.root, "clone", "-q", str(self.bare), str(clone))
        if self.remote_tip(branch) is not None:
            git(clone, "checkout", "-q", "-B", "competitor", f"origin/{branch}")
        (clone / "other.txt").write_text(text)
        git(clone, "add", "other.txt")
        git(clone, "commit", "-q", "-m", "competitor")
        git(clone, "push", "-q", str(self.bare), f"HEAD:refs/heads/{branch}")
        return git(clone, "rev-parse", "HEAD")


@pytest.fixture
def scene(tmp_path: Path) -> Iterator[Scene]:
    root = tmp_path / "ws"
    work = root / "work"
    (root / ".home").mkdir(parents=True)
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    for name in ("a.txt", "b.txt", "extra.txt"):
        (work / name).write_text(f"base {name}\n")
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "base")
    base = git(work, "rev-parse", "HEAD")
    bare = tmp_path / "remote" / "o" / "r"
    bare.mkdir(parents=True)
    git(bare, "init", "-q", "--bare", "-b", "main")
    git(work, "push", "-q", str(bare), "main")
    # the agent's work: the reviewed file, plus changes that were never reviewed
    (work / "a.txt").write_text("fixed a\n")
    (work / "extra.txt").write_text("unreviewed change\n")
    (work / "leak.txt").write_text("a new unreviewed file\n")

    askpass = tmp_path / "askpass"
    shutil.copyfile(ASKPASS_SOURCE, askpass)
    askpass.chmod(askpass.stat().st_mode | stat.S_IXUSR)
    server = GitServer(tmp_path / "remote", TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    local = LocalGit(root, askpass, server)
    runtime = FakeRuntime(exec_handler=local)
    settings = SandboxdSettings(
        app_env="test",
        sandbox_token=SecretStr(SANDBOX_TOKEN),
        sandbox_images=IMAGES,
        sandbox_allow_fixtures=True,
        sandbox_max_workspaces=2,
        sandbox_run_timeout_max=600,
    )
    app = create_sandbox_app(settings, runtime)
    workspace_id = uuid.uuid4()
    try:
        yield Scene(root, work, bare, base, runtime, local, server, app, workspace_id)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
async def ready(scene: Scene) -> AsyncIterator[Scene]:
    """The workspace exists in the fake runtime (its container is 'running')."""
    transport = httpx.ASGITransport(app=scene.app)
    async with httpx.AsyncClient(
        transport=transport,
        base_url="http://sandboxd.test",
        headers={"Authorization": f"Bearer {SANDBOX_TOKEN}"},
    ) as http:
        created = await http.post("/v1/workspaces", json={"workspace_id": str(scene.workspace_id)})
        assert created.status_code in (200, 201), created.text
    yield scene


def _data(response: httpx.Response) -> dict[str, object]:
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert isinstance(data, dict)
    return data


def _error(response: httpx.Response) -> dict[str, object]:
    error = response.json()["error"]
    assert isinstance(error, dict)
    return error


# ---- the happy path ----------------------------------------------------------------------------


async def test_a_push_creates_the_branch_with_one_commit_on_the_base(ready: Scene) -> None:
    data = _data(await ready.push())

    head = str(data["head_sha"])
    assert data["changed"] is True
    assert ready.remote_tip() == head
    assert git(ready.bare, "rev-parse", f"{head}^") == ready.base
    assert git(ready.bare, "log", "-1", "--format=%an <%ae>|%s", head) == (
        "Aegis SDLC <aegis-sdlc@users.noreply.github.com>|Fix a"
    )
    # only the branch under aegis/ was touched; main is where it was
    assert git(ready.bare, "rev-parse", "main") == ready.base
    assert git(ready.bare, "for-each-ref", "--format=%(refname)").splitlines() == [
        f"refs/heads/{BRANCH}",
        "refs/heads/main",
    ]


async def test_the_server_only_let_git_in_with_the_token_that_askpass_supplied(ready: Scene) -> None:
    _data(await ready.push())

    # git asked without credentials first, was answered 401, asked the askpass script, and then got in
    assert ready.server.auth[0] == "anonymous"
    assert "ok" in ready.server.auth and "wrong" not in ready.server.auth
    assert any("git-receive-pack" in r for r in ready.server.requests)


# ---- only the reviewed files -------------------------------------------------------------------


async def test_only_the_listed_files_are_in_the_pushed_commit(ready: Scene) -> None:
    head = str(_data(await ready.push())["head_sha"])

    files = ready.remote_files(head)

    assert files == {"a.txt": "fixed a", "b.txt": "base b.txt", "extra.txt": "base extra.txt"}
    assert "leak.txt" not in files
    # the work tree and its own index were not touched by the scratch index
    assert git(ready.work, "diff", "--name-only").splitlines() == ["a.txt", "extra.txt"]
    assert git(ready.work, "ls-files", "--others", "--exclude-standard").splitlines() == ["leak.txt"]
    assert (ready.work / "extra.txt").read_text() == "unreviewed change\n"


async def test_two_listed_files_are_pushed_and_nothing_else(ready: Scene) -> None:
    head = str(_data(await ready.push(paths=["a.txt", "leak.txt"]))["head_sha"])

    assert ready.remote_files(head) == {
        "a.txt": "fixed a",
        "b.txt": "base b.txt",
        "extra.txt": "base extra.txt",
        "leak.txt": "a new unreviewed file",
    }


async def test_a_path_is_taken_literally_and_a_glob_pushes_nothing_more(ready: Scene) -> None:
    # GIT_LITERAL_PATHSPECS: `*.txt` is a file name, not a pattern, so nothing matches and git refuses
    response = await ready.push(paths=["*.txt"])

    assert response.status_code == 502
    assert ready.remote_tip() is None


@pytest.mark.parametrize(
    "path", ["../escape", "/etc/passwd", ".git/config", "a/../b", "-A", "a\\b", "x/.GIT/y"]
)
async def test_a_path_outside_the_work_tree_is_refused_before_git_runs(ready: Scene, path: str) -> None:
    response = await ready.push(paths=[path])

    assert response.status_code == 422
    assert ready.local.calls == []


# ---- only aegis/ branches ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "branch",
    [
        "main",
        "master",
        "feature/x",
        "aegis",
        "aegis/",
        "aegis//x",
        "aegis/../main",
        "aegis/x.lock",
        "aegis/x.",
        "refs/heads/main",
        "refs/heads/aegis/x",
        "AEGIS/x",
        "aegis/ x",
        "aegis/-x",
        "aegis/x\nmain",
        "+aegis/x",
        "aegis/x:main",
        "aegis/x~1",
        "aegis/x^",
        "aegis/x*",
    ],
)
async def test_a_branch_outside_aegis_is_refused_and_git_never_runs(ready: Scene, branch: str) -> None:
    response = await ready.push(branch=branch)

    assert response.status_code == 422
    assert ready.local.calls == []
    assert ready.remote_tip("main") == ready.base


@pytest.mark.parametrize("branch", ["main", "feature/x", "aegis/../main", "+aegis/x"])
def test_the_request_model_itself_refuses_the_branch(branch: str) -> None:
    with pytest.raises(ValidationError):
        PushRequest(
            url=URL,
            branch=branch,
            base_commit="a" * 40,
            paths=["a.txt"],
            message="m",
            author_name="n",
            author_email="e@example.invalid",
            token=TOKEN,
        )


@pytest.mark.parametrize("branch", ["main", "feature/x", "aegis/../main"])
def test_the_service_refuses_a_branch_even_without_the_models_validation(scene: Scene, branch: str) -> None:
    # model_construct skips the validators: the push itself must still never reach a branch outside aegis/
    request = PushRequest.model_construct(
        url=URL,
        branch=branch,
        base_commit="a" * 40,
        paths=["a.txt"],
        message="m",
        author_name="n",
        author_email="e@example.invalid",
        token=TOKEN,
        expected_remote_head=None,
    )
    settings = SandboxdSettings(
        app_env="test",
        sandbox_token=SecretStr(SANDBOX_TOKEN),
        sandbox_images=IMAGES,
        sandbox_allow_fixtures=True,
    )
    with pytest.raises(AppError) as refused:
        SandboxService(scene.runtime, settings)._push("ws", request)
    assert refused.value.code == "branch_not_allowed"
    assert scene.local.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/o/r",
        "https://evil.example/o/r",
        "file:///etc",
        "https://github.com/o/r/../x",
        "ssh://git@github.com/o/r",
    ],
)
async def test_a_url_that_is_not_github_https_is_refused_and_git_never_runs(ready: Scene, url: str) -> None:
    response = await ready.push(url=url)

    assert response.status_code == 422
    assert ready.local.calls == []


# ---- never forced ------------------------------------------------------------------------------


async def test_the_push_command_has_no_force_and_no_plus_refspec(ready: Scene) -> None:
    _data(await ready.push())

    pushes = ready.local.pushes()
    assert len(pushes) == 1
    argv = pushes[0].argv
    assert not any(a in ("-f", "--force", "--mirror", "--delete", "-d", "--prune") for a in argv)
    assert not any(a.startswith(("--force", "+")) or ":+" in a for a in argv)
    refspecs = [a for a in argv if f":refs/heads/{BRANCH}" in a]
    assert len(refspecs) == 1 and refspecs[0].endswith(f":refs/heads/{BRANCH}")
    assert argv[argv.index("push") + 1 :][0] == "--no-verify"


async def test_a_remote_that_moved_between_the_check_and_the_push_is_not_overwritten(ready: Scene) -> None:
    first = str(_data(await ready.push())["head_sha"])
    competitor: list[str] = []
    # someone pushes to the branch after our ls-remote and fetch, just before our push
    ready.local.before_push = lambda: competitor.append(ready.competing_commit(BRANCH, "theirs"))
    # round 2 builds on `first`
    (ready.work / "a.txt").write_text("fixed a again\n")

    response = await ready.push(expected_remote_head=first, message="Fix a again")

    assert response.status_code == 502
    assert _error(response)["code"] == "push_failed"
    assert ready.remote_tip() == competitor[0] != first
    assert ready.remote_files(competitor[0]).get("other.txt") == "theirs"


async def test_a_branch_that_exists_when_none_was_expected_is_not_touched(ready: Scene) -> None:
    theirs = ready.competing_commit(BRANCH, "pre-existing")

    response = await ready.push()

    assert response.status_code == 409
    assert _error(response)["code"] == "branch_exists"
    assert ready.remote_tip() == theirs
    assert ready.local.pushes() == []


async def test_a_tip_this_item_did_not_publish_is_not_built_on(ready: Scene) -> None:
    first = str(_data(await ready.push())["head_sha"])
    theirs = ready.competing_commit(BRANCH, "someone else pushed")

    response = await ready.push(expected_remote_head=first, message="round 2")

    assert response.status_code == 409
    assert _error(response)["code"] == "branch_moved"
    assert ready.remote_tip() == theirs
    assert len(ready.local.pushes()) == 1


async def test_a_branch_deleted_on_the_remote_is_not_recreated_for_a_later_round(ready: Scene) -> None:
    first = str(_data(await ready.push())["head_sha"])
    git(ready.bare, "update-ref", "-d", f"refs/heads/{BRANCH}")

    response = await ready.push(expected_remote_head=first)

    assert response.status_code == 409
    assert _error(response)["code"] == "branch_moved"
    assert ready.remote_tip() is None


async def test_a_later_round_is_a_fast_forward_on_the_published_commit(ready: Scene) -> None:
    first = str(_data(await ready.push())["head_sha"])
    (ready.work / "a.txt").write_text("fixed a, round 2\n")

    second = _data(await ready.push(expected_remote_head=first, message="Round 2"))

    assert second["changed"] is True
    assert git(ready.bare, "rev-parse", f"{second['head_sha']}^") == first
    assert ready.remote_tip() == second["head_sha"]
    # a plain fast-forward: the old tip is an ancestor of the new one
    git(ready.bare, "merge-base", "--is-ancestor", first, str(second["head_sha"]))


async def test_the_same_files_again_change_nothing(ready: Scene) -> None:
    first = str(_data(await ready.push())["head_sha"])

    again = _data(await ready.push(expected_remote_head=first))

    assert again == {"head_sha": first, "changed": False}
    assert len(ready.local.pushes()) == 1


async def test_files_that_do_not_change_the_base_are_refused(ready: Scene) -> None:
    git(ready.work, "checkout", "-q", "--", "a.txt")

    response = await ready.push()

    assert response.status_code == 422
    assert _error(response)["code"] == "empty_change"
    assert ready.remote_tip() is None


# ---- the token ---------------------------------------------------------------------------------


async def test_the_token_is_in_the_environment_of_the_two_remote_commands_only(ready: Scene) -> None:
    _data(await ready.push())

    remote_verbs = ("ls-remote", "fetch", "push")
    for call in ready.local.calls:
        verb = next((v for v in remote_verbs if v in call.argv), None)
        if verb is None:
            assert "AEGIS_GIT_TOKEN" not in call.env and "GIT_ASKPASS" not in call.env, call.argv
        else:
            assert call.env["GIT_ASKPASS"] == ASKPASS
            assert call.env["AEGIS_GIT_TOKEN"] == TOKEN
            assert set(call.env) == {"GIT_ASKPASS", "AEGIS_GIT_TOKEN"}
    assert {v for c in ready.local.calls for v in remote_verbs if v in c.argv} == {"ls-remote", "push"}


async def test_the_token_is_in_no_argv_and_no_url(ready: Scene) -> None:
    _data(await ready.push())

    assert not any(TOKEN in part for call in ready.local.calls for part in call.argv)
    urls = [part for call in ready.local.calls for part in call.argv if part.startswith("http")]
    assert urls and all(part == URL for part in urls)
    assert all("@" not in part for part in urls)
    # no other environment variable of any command holds it either
    assert not any(
        TOKEN in value
        for call in ready.local.calls
        for key, value in call.env.items()
        if key != "AEGIS_GIT_TOKEN"
    )


async def test_the_token_is_written_nowhere_on_disk(ready: Scene) -> None:
    _data(await ready.push())

    hits: list[Path] = []
    for path in ready.root.parent.rglob("*"):
        if path.is_file() and TOKEN.encode() in path.read_bytes():
            hits.append(path)
    assert hits == []
    assert TOKEN not in (ready.work / ".git" / "config").read_text()
    assert TOKEN not in (ready.bare / "config").read_text()
    assert not any("url" in line for line in (ready.work / ".git" / "config").read_text().splitlines())


async def test_the_token_is_in_no_log_and_no_response(ready: Scene, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")

    good = await ready.push()
    # the branch now exists and is not what this push would make: a 409
    refused = await ready.push(paths=["a.txt", "extra.txt"])
    bad = await ready.push(branch="aegis/other", token="wrong-" + TOKEN)

    assert (good.status_code, refused.status_code, bad.status_code) == (200, 409, 502)
    assert TOKEN not in caplog.text
    for response in (good, refused, bad):
        assert TOKEN not in response.text
    assert "wrong-" + TOKEN not in bad.text
    assert "wrong-" + TOKEN not in caplog.text


async def test_a_wrong_token_fails_the_push_and_nothing_reaches_the_remote(ready: Scene) -> None:
    response = await ready.push(token="not-the-token")

    assert response.status_code == 502
    assert _error(response)["code"] == "push_failed"
    assert ready.remote_tip() is None
    assert "wrong" in ready.server.auth and "ok" not in ready.server.auth


async def test_a_token_that_git_echoes_back_is_redacted_from_the_error(ready: Scene) -> None:
    # a remote that quotes the token in its error text must not leak it through `details.stderr`
    def echo(name: str, argv: Sequence[str], stdin: bytes | None, env: Mapping[str, str]) -> ExecOutcome:
        if "ls-remote" in argv:
            return ExecOutcome(
                128, b"", f"fatal: could not read from https://x:{env['AEGIS_GIT_TOKEN']}@h".encode()
            )
        return ready.local(name, argv, stdin, env)

    ready.runtime.exec_handler = echo

    response = await ready.push()

    assert response.status_code == 502
    assert TOKEN not in response.text
    assert "***" in str(_error(response)["details"])
