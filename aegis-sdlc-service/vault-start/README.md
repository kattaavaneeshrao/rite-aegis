# aegis-vault-start

> **A copy.** The original is `sdk/vault-start` in aegisrite-service (copied at b027ae7), where Aegis's
> images use it. Here it is the service image's start command (the API, worker, beat, migrations and
> sandboxd). Change it there first, then copy it here unchanged, so all read Vault the same way.

The start command of the backend and knowledge-base images. When a container starts, it reads the container's secrets from OCI Vault and then runs the container's own command. No secret is stored in Kubernetes, in a file on the server, or in GitHub.

It signs in to Vault as the server itself (an OCI instance principal), so it needs no key or password to do so. With no `VAULT_*` setting it runs the command unchanged, so local Compose works exactly as before.

| Setting | Meaning |
|---|---|
| `VAULT_SECRETS` | `ENV_VAR=NAME` pairs separated by spaces. Each Vault secret goes into the command's environment. A Vault value replaces one already set. |
| `VAULT_FILES` | `/absolute/path=NAME` pairs. Each secret is written to that file, readable by its owner only. Point these at an in-memory volume, for programs that read a password file (PostgreSQL, Redis). With no command, it writes the files and stops: use it as an init container. |
| `OCI_VAULT_OCID` | The vault the secrets are in. Required when either list is set. |
| `OCI_SECRET_PREFIX` | Put before every name, for the RITE convention `<CDB>-<PDB>-<NAME>`, e.g. `CDB1-AEGISDEV-`. |
| `OCI_REGION` | The vault's region. By default, the server's own region. |

```bash
VAULT_SECRETS="DATABASE_PASSWORD=AEGIS-DB-PASSWORD JWT_SECRET=AEGIS-JWT-SECRET" \
OCI_VAULT_OCID=ocid1.vault.oc1... OCI_SECRET_PREFIX=CDB1-AEGISDEV- \
aegis-vault-start uvicorn app.main:app
```

Each secret is read once, even when several settings use it. A trailing line break is dropped, as a shell's `$(...)` would drop it.

**It fails closed.** A missing or empty secret, a refusal from Vault, or a bad setting stops the container with exit code 78, and prints one line saying which secret or setting is wrong. It never prints a secret value. A command that doesn't exist exits with 127.

**The server's dynamic group needs** `allow dynamic-group <group> to read secret-bundles in compartment <compartment>`. Restrict it to the vault with `where target.vault.id = '<vault OCID>'`.

## Development

```bash
pip install -e ".[dev]"
pytest && ruff check . && mypy
```
