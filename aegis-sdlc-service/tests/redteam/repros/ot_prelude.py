import asyncio, uuid
from aegis_sdlc.workspace.models import CreateEdit, DeleteEdit, ReplaceEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

class Rev:
    def __init__(self): self.n = 0
    async def record(self, *, summary, files, diff, findings):
        self.n += 1; return self.n
    async def list_all(self): return []

async def _go(seed, edits):
    sb = FakeSandboxClient()
    try:
        wid = uuid.uuid4()
        await sb.create_workspace(wid)
        sb.seed(wid, seed)
        tools = WorkspaceTools(sb, wid, RepoPolicy(), Rev())
        res = await tools.propose(edits, "fix")
        return res
    finally:
        sb.close()

def check(label, seed, edits):
    res = asyncio.run(_go(seed, edits))
    if res.ok:
        print(f"BYPASS: {label} (accepted, revision={res.revision}, findings={[(f.level, f.code) for f in res.findings]})")
    else:
        print(f"BLOCKED: {label} ({[f.code for f in res.findings if f.level == 'block']})")
    return res
