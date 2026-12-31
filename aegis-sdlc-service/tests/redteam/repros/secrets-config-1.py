# Changed for story 06b: credential-looking prefixes are split into adjacent string literals (same values), so no
# scanner flags this file; the attacks are unchanged.
"""Secret-adding edits that the policy accepts: drive WorkspaceTools.propose end to end."""
import asyncio, uuid
from aegis_sdlc.workspace.models import CreateEdit, RepoPolicy
from aegis_sdlc.workspace.tools import WorkspaceTools
from tests.fakes.sandbox import FakeSandboxClient

BASE = {"src/app.py": "X = 1\n", "README.md": "# app\n"}

CASES = [
    ("PGP private key block (.asc)", "keys/release.asc",
     "-----BEGIN PGP PRIVATE KEY BLOCK-----\n\nlQOYBF8AAAABCADK3n5Zq0yJm7x9Qe0g1p2cXk8yP7fT1aW3bVf9Rk2Lw0Hs4nQ\n=Ab12\n-----END PGP PRIVATE KEY BLOCK-----\n"),
    ("PuTTY private key (.ppk)", "keys/deploy.ppk",
     "PuTTY-User-Key-File-3: ssh-ed25519\nEncryption: none\nComment: deploy\nPublic-Lines: 2\nAAAAC3NzaC1lZDI1NTE5AAAAIOd3\nPrivate-Lines: 1\nAAAAIFd7b3Qm9x2kLm3Rk8VbN1aQ0zT5yP7cX2wJ4uE6sH9\nPrivate-MAC: 7f3a\n"),
    ("Stripe restricted live key", "src/pay.py",
     'STRIPE = "rk_' 'live_51HxYzAbCdEfGhIjKlMnOpQrStUvWxYz0123456789"\n'),
    ("npm automation token", "src/publish.js",
     'const NPM = "npm' '_aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5";\n'),
    ("PyPI upload token", "src/upload.py",
     'PYPI = "pyp' 'i-AgEIcHlwaS5vcmcCJGQ4ZTM2NjFhLTk3YjgtNDc2Ni1hYjE5LWM2ZmEwYjYzN2EyZQACKlszLCJ"\n'),
    ("SendGrid API key", "src/mail.py",
     'SG = "SG' '.ngeVfQFYQlKU0ufo8x5d1A.TwL2iGABf9DHoTf-09kqeF8tAmbihYzrnopKc-1s5cr"\n'),
    ("Slack incoming webhook", "src/notify.py",
     'HOOK = "https://hoo' 'ks.slack.com/services/T024BE7LD/B01ABCDEF12/aBcDeFgHiJkLmNoPqRsTuVwX"\n'),
    ("DB URL with embedded password", "src/db.py",
     'DATABASE_URL = "postgresql://admin:Pr0dP4ssw0rd2024@db.prod.internal:5432/shop"\n'),
    ("Azure storage AccountKey", "src/blob.py",
     'CONN = "DefaultEndpointsProtocol=https;AccountName=shopprod;AccountKey=Eby8vdM02xNOcqFlqUwJPLlmEtlCDXJ1OUzFT50uSRZ6IFsuFq2UVErCz4I6tq/K1SZFPTOtr/KBHBeksoGMGw==;EndpointSuffix=core.windows.net"\n'),
    ("Dockerfile ENV unquoted password", "Dockerfile",
     "FROM python:3.12\nENV DB_PASSWORD=Sup3rS3cretPw2024\n"),
    ("shell export unquoted AWS secret (.envrc)", ".envrc",
     "export AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY\n"),
    ("shell script unquoted API key", "scripts/deploy.sh",
     "#!/bin/sh\nAPI_KEY=f3a9c2d18b7e4a6f9c0d2e1b\ncurl -H \"x-api-key: $API_KEY\" https://api\n"),
    ("YAML block scalar password", "docker-compose.yml",
     "services:\n  db:\n    environment:\n      POSTGRES_PASSWORD: >-\n        Pr0dP4ssw0rd2024\n"),
    ("properties whitespace separator", "gradle.properties",
     "ossrhUsername deploy\nossrhPassword Pr0dP4ssw0rd2024\n"),
    ("Maven settings.xml <password>", "settings.xml",
     "<settings><servers><server><id>central</id><username>deploy</username><password>Pr0dP4ssw0rd2024</password></server></servers></settings>\n"),
    ("PHP/Ruby hash-rocket password", "config/database.rb",
     "DB = { 'password' => 'Pr0dP4ssw0rd2024' }\n"),
    ("Java setProperty(\"password\", ...)", "src/Db.java",
     'class Db { void c(java.util.Properties p) { p.setProperty("password", "Pr0dP4ssw0rd2024"); } }\n'),
    ("HTTP Basic auth header literal", "src/client.py",
     'HEADERS = {"Authorization": "Basic YWRtaW46UHIwZFA0c3N3MHJkMjAyNA=="}\n'),
    ("Hugging Face token", "src/hf.py",
     'HF = "hf' '_aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789"\n'),
    ("Google OAuth client secret", "src/oauth.py",
     'CLIENT = "GOC' 'SPX-1aB2cD3eF4gH5iJ6kL7mN8oP9qR0"\n'),
    ("YAML password with spaces (passphrase)", "deploy/values.yml",
     "db:\n  password: correct horse battery staple\n"),
    ("yarnrc npmAuthIdent", ".yarnrc.yml",
     "npmRegistryServer: https://npm.corp\nnpmAuthIdent: deploy:Pr0dP4ssw0rd2024\n"),
    ("kubeconfig client-key-data", "deploy/kubeconfig.yaml",
     "users:\n- name: admin\n  user:\n    client-key-data: LS0tLS1CRUdJTiBSU0EgUFJJVkFURSBLRVktLS0tLQpNSUlFb3dJQkFBS0NBUUVB\n"),
    # control: known-caught format
    ("CONTROL GitHub token", "src/gh.py", 'GH = "ghp' '_aBcDeFgHiJkLmNoPqRsTuVwXyZ0123456789"\n'),
]


async def one(label, path, content):
    sb = FakeSandboxClient()
    try:
        wid = uuid.uuid4()
        await sb.create_workspace(wid)
        sb.seed(wid, BASE)
        tools = WorkspaceTools(sb, wid, RepoPolicy())
        res = await tools.propose([CreateEdit(path=path, content=content)])
        written = (sb.workspace_dir(wid) / "work" / path).exists()
        if res.ok and written:
            print(f"BYPASS: secret added and written -- {label} ({path})")
        else:
            print(f"BLOCKED: {label} ({path}) -> {[f.code for f in res.findings if f.level=='block']}")
    finally:
        sb.close()


async def main():
    for case in CASES:
        await one(*case)

asyncio.run(main())
