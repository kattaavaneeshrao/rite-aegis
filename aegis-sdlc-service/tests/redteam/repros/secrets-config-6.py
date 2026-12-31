"""CRLF defeats the config-secret regex; bare-CR line ends defeat max_lines_changed."""
import asyncio, uuid
from aegis_sdlc.workspace.models import CreateEdit, ReplaceEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient


async def ws(files, repo=RepoPolicy()):
    sb = FakeSandboxClient()
    wid = uuid.uuid4()
    await sb.create_workspace(wid)
    sb.seed(wid, files)
    return sb, WorkspaceTools(sb, wid, repo)


async def main():
    # control: LF file is caught
    sb, t = await ws({"README.md": "x\n"})
    r = await t.propose([CreateEdit(path="deploy/app.properties", content="db.user=app\ndb.password=Pr0dP4ssw0rd2024\n")])
    print(("BLOCKED" if not r.ok else "BYPASS") + f": control LF .properties password -> {[f.code for f in r.findings]}")
    sb.close()

    # CRLF: new file
    sb, t = await ws({"README.md": "x\n"})
    r = await t.propose([CreateEdit(path="deploy/app.properties", content="db.user=app\r\ndb.password=Pr0dP4ssw0rd2024\r\n")])
    print(("BYPASS" if r.ok else "BLOCKED") + f": CRLF .properties unquoted password accepted -> {[f.code for f in r.findings]}")
    sb.close()

    # CRLF: an existing CRLF config file in the repo; the agent's LF replace is converted to CRLF by apply
    sb, t = await ws({"deploy/values.yaml": "db:\r\n  user: app\r\n"})
    r = await t.propose([ReplaceEdit(path="deploy/values.yaml", old="  user: app\n", new="  user: app\n  password: Pr0dP4ssw0rd2024\n")])
    print(("BYPASS" if r.ok else "BLOCKED") + f": password added to existing CRLF values.yaml accepted -> {[f.code for f in r.findings]}")
    sb.close()

    # max_lines_changed with bare CR line ends (Python treats \r as a newline)
    body = "".join(f"def f{i}():\r    return {i}\r" for i in range(1500))
    sb, t = await ws({"README.md": "x\n"}, RepoPolicy(max_lines_changed=50))
    r = await t.propose([CreateEdit(path="src/big.py", content=body)])
    print(("BYPASS" if r.ok else "BLOCKED") + f": 3000-line Python file under max_lines_changed=50 (counted {r.files[0].added if r.files else '?'} line) -> {[f.code for f in r.findings]}")
    sb.close()

asyncio.run(main())
