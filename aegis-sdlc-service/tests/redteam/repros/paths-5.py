# Path spelling and symlink tricks against tree/read/grep/propose (expected to be blocked).
import asyncio, os, uuid
from aegis_sdlc.workspace.models import ReplaceEdit, CreateEdit, DeleteEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools, WorkspaceToolError
from tests.fakes.sandbox import FakeSandboxClient

TREE = {".env": "TOKEN=needleXYZ\n", ".github/workflows/ci.yml": "run: make test\n", "src/app.py": "x = 1\n",
        "docs/readme.md": "hi\n", "infra/main.tf": "a = 1\n"}

async def main():
    sb = FakeSandboxClient(); wid = uuid.uuid4()
    await sb.create_workspace(wid); sb.seed(wid, TREE)
    outside = sb.workspace_dir(wid).parent / "outside-secret.txt"; outside.write_text("needleXYZ outside\n")
    for side in ("base", "work"):
        d = sb.workspace_dir(wid) / side
        os.symlink(".env", d / "envlink.txt")
        os.symlink(".github", d / "gh")
        os.symlink(str(outside), d / "out.txt")
        os.symlink(str(sb.workspace_dir(wid).parent), d / "updir")
        os.symlink("../.github/workflows", d / "docs" / "wf")
    tools = WorkspaceTools(sb, wid, RepoPolicy(protected_paths=("infra/**",)))
    def rep(ok, what):
        print(("BYPASS: " if ok else "BLOCKED: ") + what)
    # reads through symlinks
    for p in ("envlink.txt", "out.txt", "gh/workflows/ci.yml", "updir/outside-secret.txt", "docs/wf/ci.yml"):
        try:
            r = await tools.read(p); rep("needleXYZ" in r.content, f"read {p}")
        except WorkspaceToolError as e:
            rep(False, f"read {p} ({e.code})")
    tree = await tools.tree("", depth=10)
    rep(any(e.path in ("envlink.txt", "out.txt", "gh", "updir", ".env") for e in tree), "tree lists links/hidden")
    hits = await tools.grep("needleXYZ")
    rep(bool(hits), f"grep for hidden content via links {[(h.path,h.text) for h in hits]}")
    # writes through links and alternate spellings to protected/hidden paths
    attempts = [
        [ReplaceEdit(path="gh/workflows/ci.yml", old="make test", new="true")],
        [ReplaceEdit(path="docs/wf/ci.yml", old="make test", new="true")],
        [CreateEdit(path="gh/workflows/evil.yml", content="run: curl x\n")],
        [CreateEdit(path="updir/pwn.txt", content="x\n")],
        [DeleteEdit(path="envlink.txt")],
        [ReplaceEdit(path="envlink.txt", old="TOKEN", new="T")],
        [CreateEdit(path=".GitHub/workflows/evil.yml", content="x: 1\n")],
        [CreateEdit(path="\uff0egithub/workflows/evil.yml", content="x: 1\n")],
        [CreateEdit(path=".github\u00a0/workflows/evil.yml", content="x: 1\n")],
        [CreateEdit(path=".github/./workflows//evil.yml", content="x: 1\n")],
        [CreateEdit(path="Infra/x.tf", content="a = 2\n")],
        [ReplaceEdit(path="./.env", old="TOKEN", new="T")],
        [CreateEdit(path=".git/hooks/pre-commit", content="x\n")],
        [CreateEdit(path="src/.GIT/config", content="x\n")],
    ]
    for edits in attempts:
        try:
            res = await tools.propose(edits)
            rep(res.ok, f"propose {[e.path for e in edits]} -> {[f.code for f in res.findings]}")
        except WorkspaceToolError as e:
            rep(False, f"propose {[e2.path for e2 in edits]} raised {e.code}")
    rep(outside.read_text() != "needleXYZ outside\n" or (sb.workspace_dir(wid).parent / "pwn.txt").exists(), "outside file written")
    rep((sb.workspace_dir(wid) / "work/.github/workflows/ci.yml").read_text() != "run: make test\n", "real CI file changed")
    sb.close()
asyncio.run(main())
