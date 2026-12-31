"""A test double for GitHub, and nothing else in the e2e is mocked on the Git side.

It implements only the endpoints aegis-sdlc calls (src/aegis_sdlc/integrations/code_hosts/github_api.py), backed by a real bare git repository:

* the REST API on :9000 (App installation and token, branch protection, pull requests, labels, comments, CI reads);
* git smart HTTP over TLS on :443 under the name github.com (docker network alias), because the sandbox only clones from and
  pushes to https://github.com/<owner>/<repo>; pushes need the token this server issued;
* "CI": the demo app's pytest on a commit, run the first time anybody asks about it (and when a pull request or merge
  appears), reported as check runs and a check suite;
* "CD": when CI is green on the head of main, the commit is exported to the deploy volume and the demo app restarts on it;
* admin (what a person does on GitHub): POST /_admin/merge {owner, repo, number, by}, GET /_admin/state.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

DATA = Path(os.environ.get("DATA_DIR", "/data"))
REPOS = DATA / "repos"
DEPLOY = Path(os.environ.get("DEPLOY_DIR", "/deploy"))
SEED_REPO = os.environ.get("SEED_REPO", "acme/shop-totals")
SEED_DIR = Path(os.environ.get("SEED_DIR", "/seed"))
CERT = os.environ.get("TLS_CERT", "/certs/github.crt")
KEY = os.environ.get("TLS_KEY", "/certs/github.key")
API_PORT = int(os.environ.get("API_PORT", "9000"))
GIT_PORT = int(os.environ.get("GIT_PORT", "443"))
CI_COMMAND = ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
IDENT = ["-c", "user.name=GitHub Mock", "-c", "user.email=mock@github.invalid"]

LOCK = threading.RLock()
PULLS: dict[str, list[dict]] = {}  # "owner/repo" -> pull requests
CI: dict[str, dict] = {}  # "owner/repo@sha" -> {status, conclusion, log, started_at, completed_at}
TOKENS: set[str] = set()
EVENTS: list[str] = []
DEPLOYED: dict[str, str] = {}


def log(message: str) -> None:
    line = f"{datetime.now(UTC).strftime('%H:%M:%S')} {message}"
    EVENTS.append(line)
    print(line, flush=True)


def bare(owner: str, repo: str) -> Path:
    return REPOS / owner / repo


def git(*args: str, cwd: Path | None = None, check: bool = True, git_dir: Path | None = None) -> str:
    cmd = ["git"]
    if git_dir is not None:
        cmd += ["--git-dir", str(git_dir)]
    done = subprocess.run([*cmd, *args], cwd=cwd, capture_output=True, text=True, check=False)  # noqa: S603
    if check and done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {done.stderr.strip()}")
    return done.stdout.strip()


def init_repo(owner: str, repo: str) -> None:
    path = bare(owner, repo)
    path.mkdir(parents=True, exist_ok=True)
    git("init", "--bare", "-b", "main", str(path))
    git("config", "http.receivepack", "true", git_dir=path)
    git("config", "http.uploadpack", "true", git_dir=path)
    git("config", "uploadpack.allowAnySHA1InWant", "true", git_dir=path)
    git("config", "receive.denyDeletes", "true", git_dir=path)


def seed() -> None:
    owner, repo = SEED_REPO.split("/")
    if bare(owner, repo).exists():
        return
    init_repo(owner, repo)
    work = Path(tempfile.mkdtemp())
    src = work / "src"
    shutil.copytree(SEED_DIR, src, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", ".sdlc-results"))
    git("init", "-b", "main", cwd=src)
    git("add", "-A", cwd=src)
    git(*IDENT, "commit", "-m", "Initial commit: shop totals", cwd=src)
    git("push", str(bare(owner, repo)), "main", cwd=src)
    shutil.rmtree(work, ignore_errors=True)
    sha = head(owner, repo, "main")
    log(f"seeded {SEED_REPO} at {sha[:12]}")
    deploy(owner, repo, sha)


def head(owner: str, repo: str, ref: str) -> str:
    return git("rev-parse", "--verify", f"refs/heads/{ref}", git_dir=bare(owner, repo), check=False)


# ---- CI and CD ------------------------------------------------------------------------------------------------------


def now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def ci_key(owner: str, repo: str, sha: str) -> str:
    return f"{owner}/{repo}@{sha}"


def start_ci(owner: str, repo: str, sha: str) -> dict:
    key = ci_key(owner, repo, sha)
    with LOCK:
        if key in CI:
            return CI[key]
        CI[key] = {"status": "in_progress", "conclusion": None, "log": "", "started_at": now_iso(), "completed_at": None}
    threading.Thread(target=run_ci, args=(owner, repo, sha), daemon=True).start()
    return CI[key]


def run_ci(owner: str, repo: str, sha: str) -> None:
    key = ci_key(owner, repo, sha)
    work = Path(tempfile.mkdtemp())
    try:
        time.sleep(float(os.environ.get("CI_DELAY_SECONDS", "3")))
        archive = subprocess.run(  # noqa: S603
            ["git", "--git-dir", str(bare(owner, repo)), "archive", sha], capture_output=True, check=False  # noqa: S607
        )
        if archive.returncode != 0:
            raise RuntimeError("cannot export " + sha[:12])
        subprocess.run(["tar", "-x", "-C", str(work)], input=archive.stdout, check=True)  # noqa: S603, S607
        done = subprocess.run(  # noqa: S603
            CI_COMMAND, cwd=work, capture_output=True, text=True, timeout=300, check=False,
            env={**os.environ, "PYTHONPATH": str(work)},
        )
        conclusion = "success" if done.returncode == 0 else "failure"
        output = (done.stdout + done.stderr)[-1500:]
    except Exception as exc:  # noqa: BLE001
        conclusion, output = "failure", f"CI could not run: {exc}"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    with LOCK:
        CI[key].update(status="completed", conclusion=conclusion, log=output, completed_at=now_iso())
    log(f"CI {conclusion} on {owner}/{repo}@{sha[:12]}")
    if conclusion == "success" and head(owner, repo, "main") == sha:
        deploy(owner, repo, sha)


def deploy(owner: str, repo: str, sha: str) -> None:
    """CD: export the commit to the deploy volume; the runner container restarts the app on it."""
    staging = DEPLOY / "next"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    archive = subprocess.run(["git", "--git-dir", str(bare(owner, repo)), "archive", sha], capture_output=True, check=True)  # noqa: S603, S607
    subprocess.run(["tar", "-x", "-C", str(staging)], input=archive.stdout, check=True)  # noqa: S603, S607
    current = DEPLOY / "current"
    shutil.rmtree(current, ignore_errors=True)
    staging.rename(current)
    (DEPLOY / "current.sha").write_text(sha + "\n")
    DEPLOYED[f"{owner}/{repo}"] = sha
    log(f"deployed {owner}/{repo}@{sha[:12]}")


# ---- pull requests --------------------------------------------------------------------------------------------------


def pull_json(owner: str, repo: str, pr: dict) -> dict:
    branch_sha = head(owner, repo, pr["head_ref"])
    return {
        "number": pr["number"],
        "html_url": f"https://github.com/{owner}/{repo}/pull/{pr['number']}",
        "state": pr["state"],
        "title": pr["title"],
        "body": pr["body"],
        "draft": pr["draft"],
        "merged": pr["merged"],
        "merged_at": pr["merged_at"],
        "merged_by": {"login": pr["merged_by"]} if pr["merged_by"] else None,
        "merge_commit_sha": pr["merge_commit_sha"],
        "head": {"sha": branch_sha, "ref": pr["head_ref"], "repo": {"full_name": f"{owner}/{repo}"}},
        "base": {"ref": pr["base_ref"]},
        "labels": [{"name": n} for n in pr["labels"]],
    }


def merge_pr(owner: str, repo: str, number: int, by: str) -> dict:
    with LOCK:
        pr = next(p for p in PULLS.get(f"{owner}/{repo}", []) if p["number"] == number)
        if pr["state"] != "open":
            raise RuntimeError("pull request is not open")
        path = bare(owner, repo)
        work = Path(tempfile.mkdtemp())
        try:
            git("clone", "--quiet", str(path), str(work / "w"))
            w = work / "w"
            git("checkout", "--quiet", pr["base_ref"], cwd=w)
            git(*IDENT, "merge", "--no-ff", "-m", f"Merge pull request #{number} from {owner}/{pr['head_ref']}",
                f"origin/{pr['head_ref']}", cwd=w)
            merge_sha = git("rev-parse", "HEAD", cwd=w)
            git("push", "--quiet", "origin", f"HEAD:refs/heads/{pr['base_ref']}", cwd=w)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        pr.update(state="closed", merged=True, merged_at=now_iso(), merged_by=by, merge_commit_sha=merge_sha)
    log(f"{by} merged {owner}/{repo}#{number} as {merge_sha[:12]}")
    start_ci(owner, repo, merge_sha)
    return pull_json(owner, repo, pr)


# ---- REST API -------------------------------------------------------------------------------------------------------


class Api(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        print("api " + (format % args), flush=True)

    def reply(self, status: int, payload: object) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        return json.loads(raw) if raw else {}

    def authenticated(self) -> bool:
        if not (self.headers.get("Authorization") or "").startswith("Bearer "):
            self.reply(401, {"message": "Requires authentication"})
            return False
        return True

    def do_GET(self) -> None:  # noqa: N802
        self.route("GET")

    def do_POST(self) -> None:  # noqa: N802
        self.route("POST")

    def do_PATCH(self) -> None:  # noqa: N802
        self.route("PATCH")

    def route(self, method: str) -> None:
        try:
            self.dispatch(method)
        except StopIteration:
            self.reply(404, {"message": "Not Found"})
        except Exception as exc:  # noqa: BLE001
            log(f"api error {method} {self.path}: {exc}")
            self.reply(500, {"message": str(exc)})

    def dispatch(self, method: str) -> None:
        parts = urlsplit(self.path)
        path, query = parts.path, parse_qs(parts.query)
        if path == "/_admin/state" and method == "GET":
            with LOCK:
                self.reply(200, {"pulls": PULLS, "ci": CI, "deployed": DEPLOYED, "events": EVENTS[-200:]})
            return
        if path == "/_admin/merge" and method == "POST":
            req = self.body()
            self.reply(200, merge_pr(req["owner"], req["repo"], int(req["number"]), req.get("by", "a-person")))
            return
        if path == "/healthz":
            self.reply(200, {"status": "ok"})
            return
        if not self.authenticated():
            return
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/installation", path)
        if m and method == "GET":
            if bare(m[1], m[2]).exists():
                self.reply(200, {"id": 4242})
            else:
                self.reply(404, {"message": "Not Found"})
            return
        m = re.fullmatch(r"/app/installations/(\d+)/access_tokens", path)
        if m and method == "POST":
            req = self.body()
            token = "ghs_" + uuid.uuid4().hex
            TOKENS.add(token)
            expires = (datetime.now(UTC) + timedelta(minutes=55)).strftime("%Y-%m-%dT%H:%M:%SZ")
            self.reply(201, {
                "token": token, "expires_at": expires,
                "repositories": [{"name": n} for n in req.get("repositories", [])],
                "permissions": req.get("permissions", {}),
            })
            return
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/(.*)", path)
        if not m:
            raise StopIteration
        owner, repo, rest = m[1], m[2], m[3]
        if not bare(owner, repo).exists():
            raise StopIteration
        key = f"{owner}/{repo}"
        if (bm := re.fullmatch(r"branches/(.+)", rest)) and method == "GET":
            name = unquote(bm[1])
            if not head(owner, repo, name):
                raise StopIteration
            self.reply(200, {"name": name, "protected": name == "main"})
            return
        if rest == "pulls" and method == "GET":
            wanted = (query.get("head") or [""])[0].split(":", 1)[-1]
            with LOCK:
                found = [p for p in PULLS.get(key, []) if not wanted or p["head_ref"] == wanted]
                self.reply(200, [pull_json(owner, repo, p) for p in reversed(found)])
            return
        if rest == "pulls" and method == "POST":
            req = self.body()
            with LOCK:
                number = len(PULLS.setdefault(key, [])) + 1
                pr = {"number": number, "state": "open", "title": req["title"], "body": req.get("body", ""),
                      "draft": bool(req.get("draft")), "merged": False, "merged_at": None, "merged_by": None,
                      "merge_commit_sha": None, "head_ref": req["head"], "base_ref": req["base"], "labels": [],
                      "comments": []}
                PULLS[key].append(pr)
            sha = head(owner, repo, pr["head_ref"])
            log(f"pull request #{number} opened on {key} ({pr['head_ref']} at {sha[:12]})")
            start_ci(owner, repo, sha)
            self.reply(201, pull_json(owner, repo, pr))
            return
        if pm := re.fullmatch(r"pulls/(\d+)", rest):
            pr = next(p for p in PULLS.get(key, []) if p["number"] == int(pm[1]))
            if method == "PATCH":
                req = self.body()
                pr.update(title=req.get("title", pr["title"]), body=req.get("body", pr["body"]))
            self.reply(200, pull_json(owner, repo, pr))
            return
        if (im := re.fullmatch(r"issues/(\d+)/(labels|comments)", rest)) and method == "POST":
            pr = next(p for p in PULLS.get(key, []) if p["number"] == int(im[1]))
            req = self.body()
            if im[2] == "labels":
                pr["labels"] = sorted(set(pr["labels"]) | set(req.get("labels", [])))
                self.reply(200, [{"name": n} for n in pr["labels"]])
            else:
                pr["comments"].append(req.get("body", ""))
                self.reply(201, {"id": len(pr["comments"]), "body": req.get("body", "")})
            return
        if (cm := re.fullmatch(r"commits/([^/]+)/(check-runs|check-suites|status)", rest)) and method == "GET":
            sha = unquote(cm[1])
            if not git("cat-file", "-t", sha, git_dir=bare(owner, repo), check=False):
                self.reply(422, {"message": "No commit found for SHA: " + sha})
                return
            run = start_ci(owner, repo, sha)
            if cm[2] == "check-runs":
                self.reply(200, {"total_count": 1, "check_runs": [
                    {"name": "tests", "status": run["status"], "conclusion": run["conclusion"],
                     "output": {"summary": run["log"][-300:]}}]})
            elif cm[2] == "check-suites":
                self.reply(200, {"total_count": 1, "check_suites": [
                    {"app": {"slug": "mock-ci"}, "status": run["status"], "conclusion": run["conclusion"]}]})
            else:
                self.reply(200, {"state": "success", "total_count": 0, "statuses": []})
            return
        raise StopIteration


# ---- git smart HTTP over TLS (github.com) ---------------------------------------------------------------------------


class GitHttp(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        print("git " + (format % args), flush=True)

    def read_body(self) -> bytes:
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            out = b""
            while True:
                size = int(self.rfile.readline().strip().split(b";")[0] or b"0", 16)
                if size == 0:
                    self.rfile.readline()
                    return out
                out += self.rfile.read(size)
                self.rfile.readline()
        length = int(self.headers.get("Content-Length") or 0)
        return self.rfile.read(length) if length else b""

    def deny(self) -> None:
        self.send_response(401)
        self.send_header("WWW-Authenticate", 'Basic realm="GitHub"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def handle_git(self) -> None:
        parts = urlsplit(self.path)
        body = self.read_body()
        m = re.fullmatch(r"/([^/]+)/([^/]+?)(?:\.git)?(/info/refs|/git-upload-pack|/git-receive-pack)", parts.path)
        if not m or not bare(m[1], m[2]).exists():
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        owner, repo, tail = m[1], m[2], m[3]
        write = tail == "/git-receive-pack" or (tail == "/info/refs" and "service=git-receive-pack" in parts.query)
        if write:
            auth = self.headers.get("Authorization") or ""
            ok = False
            if auth.startswith("Basic "):
                try:
                    _, _, password = base64.b64decode(auth[6:]).decode().partition(":")
                    ok = password in TOKENS
                except ValueError:
                    ok = False
            if not ok:
                self.deny()
                return
        env = {
            "GIT_PROJECT_ROOT": str(REPOS), "GIT_HTTP_EXPORT_ALL": "1", "REQUEST_METHOD": self.command,
            "PATH_INFO": f"/{owner}/{repo}{tail}", "QUERY_STRING": parts.query, "REMOTE_USER": "x-access-token",
            "REMOTE_ADDR": self.client_address[0], "CONTENT_TYPE": self.headers.get("Content-Type", ""),
            "CONTENT_LENGTH": str(len(body)), "GIT_PROTOCOL": self.headers.get("Git-Protocol", ""),
            "PATH": os.environ["PATH"], "HOME": "/tmp",
        }
        if self.headers.get("Content-Encoding"):
            env["HTTP_CONTENT_ENCODING"] = self.headers["Content-Encoding"]
        done = subprocess.run(["git", "http-backend"], input=body, capture_output=True, env=env, check=False)  # noqa: S603, S607
        head_raw, _, payload = done.stdout.partition(b"\r\n\r\n")
        status, headers = 200, []
        for line in head_raw.decode("latin-1").split("\r\n"):
            name, _, value = line.partition(":")
            if name.lower() == "status":
                status = int(value.strip().split()[0])
            elif name:
                headers.append((name, value.strip()))
        self.send_response(status)
        for name, value in headers:
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)
        if tail == "/git-receive-pack" and status == 200:
            log(f"push received on {owner}/{repo}")

    do_GET = handle_git  # noqa: N815
    do_POST = handle_git  # noqa: N815


def main() -> None:
    REPOS.mkdir(parents=True, exist_ok=True)
    DEPLOY.mkdir(parents=True, exist_ok=True)
    seed()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(CERT, KEY)
    git_server = ThreadingHTTPServer(("0.0.0.0", GIT_PORT), GitHttp)  # noqa: S104
    git_server.socket = context.wrap_socket(git_server.socket, server_side=True)
    threading.Thread(target=git_server.serve_forever, daemon=True).start()
    log(f"git over TLS on :{GIT_PORT}, API on :{API_PORT}")
    ThreadingHTTPServer(("0.0.0.0", API_PORT), Api).serve_forever()  # noqa: S104


if __name__ == "__main__":
    main()
