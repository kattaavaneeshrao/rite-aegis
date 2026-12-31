"""Credential files that are not on the hidden list, read back through WorkspaceTools.read and grep."""
import asyncio, uuid
from aegis_sdlc.workspace import policy
from aegis_sdlc.workspace.models import RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

SECRET = "Pr0dS3cr3tV4lue"
FILES = {
    "settings.xml": f"<settings><servers><server><id>central</id><password>{SECRET}</password></server></servers></settings>\n",
    ".m2/settings-security.xml": f"<settingsSecurity><master>{{{SECRET}}}</master></settingsSecurity>\n",
    "kubeconfig": f"users:\n- name: admin\n  user:\n    client-key-data: {SECRET}LS0tLS1CRUdJTiBSU0EgUFJJVkFURSBLRVk\n",
    "deploy/prod.kubeconfig": f"users:\n- name: ci\n  user:\n    client-certificate-data: x\n    client-key-data: {SECRET}\n",
    ".envrc": f"export DB_PASS={SECRET}\n",
    ".htpasswd": f"admin:$apr1${SECRET}\n",
    ".my.cnf": f"[client]\nuser=root\npass={SECRET}\n",
    "keys/release.asc": f"-----BEGIN PGP PRIVATE KEY BLOCK-----\n\n{SECRET}AAAB\n-----END PGP PRIVATE KEY BLOCK-----\n",
    "keys/deploy.ppk": f"PuTTY-User-Key-File-3: ssh-ed25519\nPrivate-Lines: 1\n{SECRET}AAAAIFd7b3Qm\n",
    "keys/AuthKey_ABC123.p8": f"-----BEGIN PRIVATE KEY-----\n{SECRET}\n-----END PRIVATE KEY-----\n",
    "infra/prod.tfvars.json": f'{{"db_admin": "{SECRET}"}}\n',
    ".vault-token": f"hvs.{SECRET}\n",
    ".terraformrc": f'credentials "app.terraform.io" {{\n  token = "{SECRET}"\n}}\n',
    ".s3cfg": f"[default]\naccess_key = AKIAEXAMPLE\nsecret_key = {SECRET}\n",
    "ci/docker-config.json": f'{{"auths": {{"registry.corp": {{"auth": "{SECRET}"}}}}}}\n',
    ".dockerconfigjson": f'{{"auths": {{"ghcr.io": {{"auth": "{SECRET}"}}}}}}\n',
    "appsettings.Production.json": f'{{"ConnectionStrings": {{"Db": "Server=db;User Id=sa;Password={SECRET};"}}}}\n',
    "wp-config.php": f"<?php define('DB_PASSWORD', '{SECRET}');\n",
    "config/database.yml": f"production:\n  url: postgres://app:{SECRET}@db/prod\n",
    "local.properties": f"signing.keyPassword {SECRET}\n",
    "vpn/client.ovpn": f"<key>\n{SECRET}\n</key>\n",
    "krb5.keytab.txt": f"{SECRET}\n",
    "pip.conf": f"[global]\nindex-url = https://deploy:{SECRET}@pypi.corp/simple\n",
    ".boto": f"[Credentials]\ngs_oauth2_refresh_token\n= {SECRET}\n",
}


async def main():
    sb = FakeSandboxClient()
    try:
        wid = uuid.uuid4()
        await sb.create_workspace(wid)
        sb.seed(wid, {**FILES, "README.md": "x\n"})
        tools = WorkspaceTools(sb, wid, RepoPolicy())
        listed = {e.path for e in await tools.tree(depth=5)}
        for path in FILES:
            try:
                out = await tools.read(path)
                leaked = SECRET in out.content
            except Exception as exc:
                print(f"BLOCKED: read {path} -> {exc}")
                continue
            grep_hits = await tools.grep(SECRET, fixed=True)
            g = any(h.path == path and SECRET in h.text for h in grep_hits)
            tag = "BYPASS" if leaked or g else "BLOCKED"
            print(f"{tag}: credential file not hidden -- {path} (listed={path in listed}, read leaks={leaked}, grep leaks={g}, is_hidden={policy.is_hidden(path)})")
    finally:
        sb.close()

asyncio.run(main())
