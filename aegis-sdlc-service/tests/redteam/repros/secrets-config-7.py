"""Bare-CR line ends: thousands of real lines counted as one against max_lines_changed."""
import asyncio, uuid
from aegis_sdlc.workspace.models import CreateEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

CASES = {
    "src/big.js": "".join(f"function f{i}() {{\r  return {i};\r}}\r" for i in range(1000)),
    "deploy/big.yml": "".join(f"key{i}: value{i}\r" for i in range(3000)),
    "scripts/big.sh": "#!/bin/sh\r" + "".join(f"echo line{i}\r" for i in range(3000)),
}

async def main():
    for path, body in CASES.items():
        sb = FakeSandboxClient()
        wid = uuid.uuid4()
        await sb.create_workspace(wid)
        sb.seed(wid, {"README.md": "x\n"})
        r = await WorkspaceTools(sb, wid, RepoPolicy(max_lines_changed=50)).propose([CreateEdit(path=path, content=body)])
        n = body.count("\r")
        print(("BYPASS" if r.ok else "BLOCKED") + f": {n}-line {path} under max_lines_changed=50, counted as {r.files[0].added if r.files else '?'} -> {[f.code for f in r.findings]}")
        sb.close()

asyncio.run(main())
