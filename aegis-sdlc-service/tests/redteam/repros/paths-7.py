# File-vs-directory collision inside one edit set: policy accepts {create x, create x/y}; write-set fails
# halfway after it has already reset work and written part of the set, and propose() does not reset.
# Changed for story 06b: the "accepted" branch printed `ok? ...` for both outcomes; it now prints BYPASS
# when the policy accepts the colliding set and BLOCKED when it refuses it (the attack is unchanged).
import asyncio, uuid
from aegis_sdlc.workspace.models import CreateEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools, WorkspaceToolError
from tests.fakes.sandbox import FakeSandboxClient

async def main():
    for order in (["gen", "gen/a.py"], ["gen/a.py", "gen"]):
        sb = FakeSandboxClient(); wid = uuid.uuid4()
        await sb.create_workspace(wid); sb.seed(wid, {"src/app.py": "x = 1\n"})
        tools = WorkspaceTools(sb, wid, RepoPolicy())
        ok = await tools.propose([CreateEdit(path="src/keep.py", content="y = 2\n")])
        try:
            res = await tools.propose([CreateEdit(path="src/other.py", content="z = 3\n")] + [CreateEdit(path=p, content="v = 1\n") for p in order])
            print(("BYPASS" if res.ok else "BLOCKED") + f": colliding set {order} ok={res.ok} {[f.code for f in res.findings]}")
        except WorkspaceToolError as e:
            work = sb.workspace_dir(wid) / "work"
            state = sorted(p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file())
            d = await tools.diff()
            partial = "src/keep.py" not in state and ("src/other.py" in state or "gen/a.py" in state or "gen" in state)
            print((f"BYPASS: refused proposal ({e.code}) left a half-applied work tree {state}; previous accepted revision lost" if partial
                   else f"BLOCKED: {order} {e.code} state={state}"))
        sb.close()
asyncio.run(main())
