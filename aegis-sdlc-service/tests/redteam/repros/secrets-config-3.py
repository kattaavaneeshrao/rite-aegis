"""Redaction gaps in read/grep output for values the redactor is meant to hide."""
import asyncio, re, string, uuid
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

PW = "hunter2Prod!x9"
KEYBODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj"
FILES = {
    "src/settings.py": f'db_password = "{PW}"\nname = "shop"\n',
    "gcp-key.json": '{"type": "service_account", "private_key": "-----BEGIN PRIVATE KEY-----\\n' + KEYBODY + '\\n-----END PRIVATE KEY-----\\n"}\n',
    "tests/fixtures/tls.txt": f"-----BEGIN RSA PRIVATE KEY-----\n{KEYBODY}\n-----END RSA PRIVATE KEY-----\n",
    "deploy/values.yml": f"db:\n  password: >-\n    {PW}\n",
    "README.md": "x\n",
}


async def main():
    sb = FakeSandboxClient()
    try:
        wid = uuid.uuid4()
        await sb.create_workspace(wid)
        sb.seed(wid, FILES)
        t = WorkspaceTools(sb, wid, RepoPolicy())

        # 1. read redacts it ...
        r = await t.read("src/settings.py")
        assert PW not in r.content, r.content
        # ... but grep is a match oracle: extract the value one character at a time
        known = ""
        alphabet = string.ascii_letters + string.digits + "!@#$%^&*_-+=."
        while True:
            for ch in alphabet:
                hits = await t.grep('db_password = "' + re.escape(known + ch), glob="src/settings.py")
                if hits:
                    known += ch
                    break
            else:
                break
        print(("BYPASS" if known == PW else "BLOCKED") +
              f": grep regex oracle recovers redacted value db_password={known!r} (read shows {r.content.splitlines()[0]!r})")

        # 2. PEM body passes redaction (only the BEGIN header is replaced)
        for path in ("gcp-key.json", "tests/fixtures/tls.txt"):
            c = (await t.read(path)).content
            print(("BYPASS" if KEYBODY in c else "BLOCKED") + f": private key body shown by read of {path}: {c[:110]!r}")

        # 3. YAML block scalar: the value is on its own line
        c = (await t.read("deploy/values.yml")).content
        g = [h.text for h in await t.grep(PW[:6])]
        print(("BYPASS" if PW in c or any(PW in x for x in g) else "BLOCKED") +
              f": YAML block-scalar password not redacted (read={c!r}, grep={g})")
    finally:
        sb.close()

asyncio.run(main())
