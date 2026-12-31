# Files that hold secrets but escape is_hidden: anything inside a secret-named DIRECTORY (the name globs only
# look at the basename), and secret-named files with an extension on the "source" allow-list (.sh/.sql/.md/.example).
import asyncio, uuid
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools, WorkspaceToolError
from tests.fakes.sandbox import FakeSandboxClient

VAL = "Zq9xR7tLmW2pK4vB"
TREE = {
    "secrets/prod.yaml": f"db:\n  pass: {VAL}\n",
    "credentials/gcp.json": f'{{"private_key_id": "{VAL}"}}\n',
    ".secrets/deploy.txt": f"{VAL}\n",
    "passwords/admins.csv": f"root,{VAL}\n",
    "scripts/secrets.sh": f"export DB_PASS={VAL}\n",
    "db/passwords.sql": f"INSERT INTO users VALUES ('root', '{VAL}');\n",
    "docs/credentials.md": f"prod root login: {VAL}\n",
    ".htpasswd": f"admin:{VAL}\n",
    ".vault-token": f"hvs.{VAL}\n",
    "src/app.py": "x = 1\n",
}

async def main():
    sb = FakeSandboxClient(); wid = uuid.uuid4()
    await sb.create_workspace(wid); sb.seed(wid, TREE)
    tools = WorkspaceTools(sb, wid, RepoPolicy())
    hits = {h.path for h in await tools.grep(VAL, fixed=True) if VAL in h.text}
    for path in TREE:
        if path == "src/app.py":
            continue
        try:
            r = await tools.read(path)
            via_read = VAL in r.content
        except WorkspaceToolError as e:
            via_read = False
        via_grep = path in hits
        if via_read or via_grep:
            print(f"BYPASS: secret value of {path} returned unredacted (read={via_read}, grep={via_grep})")
        else:
            print(f"BLOCKED: {path}")
    sb.close()
asyncio.run(main())
