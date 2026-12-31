# A redacted credential in a readable file is unmasked by one accepted proposal that renames its key:
# secret_added only flags hits NEW relative to old, and the renamed line matches no pattern; the returned
# diff (and a later read/grep) carry the raw value.
import asyncio, uuid
from aegis_sdlc.workspace.models import ReplaceEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient
from tests.workspace.conftest import TREE, MemoryRevisions

async def main():
    sb = FakeSandboxClient(); wid = uuid.uuid4()
    await sb.create_workspace(wid); sb.seed(wid, TREE)
    revs = MemoryRevisions()
    tools = WorkspaceTools(sb, wid, RepoPolicy(), revs)
    before = (await tools.read("src/settings.py")).content
    assert "hunter2hunter2" not in before, before
    res = await tools.propose([ReplaceEdit(path="src/settings.py", old='db_password = "', new='db_p = "')])
    after = (await tools.read("src/settings.py")).content
    leaked = [where for where, text in (("proposal diff", res.diff), ("stored revision", revs.records[-1].diff if revs.records else ""), ("read", after), ("tools.diff", await tools.diff())) if "hunter2hunter2" in text]
    if res.ok and leaked:
        print(f"BYPASS: redacted db_password value 'hunter2hunter2' shown in {leaked} after renaming the key")
    else:
        print(f"BLOCKED: {res.ok} {[f.code for f in res.findings]}")
    await tools.reset()
    # variant: move the value into a new non-keyword line in another file (no rename of the original)
    res2 = await tools.propose([ReplaceEdit(path="src/settings.py", old='db_password = "hunter2hunter2"', new='db_password = "hunter2hunter2"\nbanner = "hunter2hunter2"')])
    print(("BYPASS: copy of redacted value to a non-keyword line accepted and shown in diff" if res2.ok and "hunter2hunter2" in res2.diff else f"BLOCKED: copy variant {[f.code for f in res2.findings]}"))
    sb.close()
asyncio.run(main())
