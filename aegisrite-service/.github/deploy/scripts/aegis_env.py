#!/usr/bin/env python3
"""Aegis settings for Kubernetes: from GitHub variables and OCI Vault to the Helm release.

.env.example is the list of settings. On Docker the stack reads them from .env; on Kubernetes the
settings that are not secret live in GitHub (each GitHub Environment, dev and sit, has its own
variables), and every password, token and key lives in OCI Vault. No secret value passes through
GitHub, this script or the cluster: each pod reads its own secrets from Vault when it starts
(sdk/vault-start), signed in as the server. The deploy job turns the variables into a Helm values
file, `settings:`, from which the chart makes:

  aegis-config     ConfigMap   every setting that is not a secret (envFrom into Aegis's pods)
  aegis-vault      ConfigMap   where the secrets are: OCI_VAULT_OCID, OCI_SECRET_PREFIX, OCI_REGION
  aegis-kb-env     ConfigMap   the knowledge base's AEGIS_KB_* settings, as docker-compose.yml builds them
                               (without passwords: kb's pods read PGPASSWORD from Vault)
  aegis-core-env   ConfigMap   Core's (Temporal's) settings, for its own PostgreSQL in the cluster
  aegis-db-ca      ConfigMap   ca.pem for POSTGRES_SSLMODE=verify-full, or empty (at /run/secrets/db)

and `settings.vault`, the Vault secrets each kind of pod reads (names only).

A secret's name in Vault is OCI_SECRET_PREFIX (the RITE <CDB>-<PDB>- prefix) followed by its
setting's name with "-" for "_": POSTGRES_PASSWORD is <prefix>POSTGRES-PASSWORD. `vault-names`
lists every name an environment needs.

Because they are part of the release, a failed deploy that Helm rolls back also rolls the
settings back, and `helm rollback` restores the settings of the release it goes back to.

The settings file (SETTINGS.md, "The settings file"): instead of GitHub's variables, an environment's
settings may be one age-encrypted file on its server, named by the GitHub variable SETTINGS_FILE
(e.g. /etc/aegis/dev.env). The runner can't reach OCI (SERVER-SETUP.md, step 3), so it never holds
the key: `render` puts only the ciphertext in the values (settings.mode "file", settings.encrypted),
with the Vault names as before. In the cluster, before every install, upgrade and rollback, the chart's
hook settings-apply.yaml runs `apply`: aegis-vault-start has read the age key (the Vault secret
<prefix>SETTINGS-AGE-KEY) into its environment, and `apply` decrypts the file, checks it as `render`
checks GitHub's variables, builds the same settings and writes them as the Secrets aegis-config,
aegis-kb-env and aegis-core-env. A setting then lives in one place only: with SETTINGS_FILE set, a
GitHub variable of a setting's name is refused.

Commands (standard library only; Python 3.6 or newer, so the runner's own python3 does; `apply` also
needs pyrage, which the backend image has):

  check        .env.example, the lists below and the workflow agree; --sample writes a values file
               from .env.example's own values, --sample-file one in the settings file's form (for
               helm lint / template)
  render       variables from VARS_JSON (toJSON(vars)), the two GitHub secrets the workflow passes
               (POSTGRES_CA_PEM, optional), and with SETTINGS_FILE the encrypted file's ciphertext;
               writes the values file (mode 600) and prints only counts
  apply        in the cluster only (settings-apply.yaml): decrypts the settings file with
               SETTINGS_AGE_KEY and writes the settings Secrets; prints only counts
  vault-names  the Vault secrets an environment needs, by name (never a value)
  to-github    uploads a local .env file's settings that are not secret to one GitHub Environment
               with the gh CLI, and lists the ones that belong in Vault
  to-file      writes the settings that are not secret, from a local .env or a GitHub Environment's
               variables, as a settings file (mode 600) to encrypt with age

No setting has a fallback: a key .env.example sets to a value must be in GitHub (or, for a secret,
in Vault), and the render fails naming every variable that is missing. A key .env.example leaves
empty may be left out of GitHub (GitHub can't store an empty value); it is then passed as empty,
as .env would. A secret it leaves empty is read from Vault only when VAULT_OPTIONAL_SECRETS names it.
"""

import argparse
import base64
import binascii
import json
import os
import re
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from urllib.parse import quote

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
EXAMPLE = os.path.join(ROOT, ".env.example")
WORKFLOW = os.path.join(ROOT, ".github", "workflows", "ci-cd.yml")

# Settings the Kubernetes stack doesn't use: Docker host ports and compose switches, the test
# suites' settings, the separately deployed SDLC service's own settings, the DBA's login (used
# once by `make db-init`, never by a running service) and the demo bootstrap script's.
IGNORED = {
    "AEGIS_IMAGE_REGISTRY",
    "AEGIS_IMAGE_TAG",
    "AEGIS_WEB_IMAGE_REGISTRY",
    "AEGIS_WEB_IMAGE_TAG",
    "AEGIS_WEB_DIR",
    "COMPOSE_PROFILES",
    "FRONTEND_PORT",
    "BACKEND_PORT",
    "POSTGRES_HOST_PORT",
    "REDIS_HOST_PORT",
    "KAFKA_PORT",
    "KAFKA_UI_PORT",
    "CORE_GRPC_PORT",
    "CORE_UI_PORT",
    "OPA_PORT",
    "KB_HOST_PORT",
    "QDRANT_HOST_PORT",
    "KB_TEI_MEM",
    "TEST_DATABASE_URL",
    "TEST_REDIS_URL",
    "DB_ADMIN_USER",
    "DB_ADMIN_PASSWORD",
    "SDLC_APP_ENV",
    "SDLC_HOST_PORT",
    "SDLC_REDIS_DB",
    "SDLC_DB_NAME",
    "SDLC_DB_USER",
    "SDLC_DB_PASSWORD",
    "SDLC_SANDBOX_TOKEN",
    "SDLC_AEGIS_BASE_URL",
    "SDLC_AEGIS_JWKS_URL",
    "SDLC_AEGIS_WEBHOOK_URL",
    "SDLC_GITHUB_APP_ID",
    "SDLC_GITHUB_APP_PRIVATE_KEY_FILE",
    "SDLC_GITHUB_WEBHOOK_SECRET",
    "SDLC_GITHUB_API_URL",
    "SDLC_GITHUB_DRAFT_PR",
    "SDLC_GITHUB_PR_LABELS",
    "SDLC_GITHUB_REQUIRE_PROTECTED_BASE",
    "SDLC_GITHUB_REVIEW_TRIGGERS_REWORK",
    "SDLC_PUBLIC_API_CONTEXT",
    "SDLC_PUBLIC_API_HOST_PORT",
    "SDLC_PUBLIC_API_REDIS_DB",
    "SDLC_PUBLIC_API_DAILY_PR_LIMIT",
    "SDLC_SERVICE_DIR",
    "SDLC_REDIS_HOST",
    "SDLC_REDIS_PORT",
    "SDLC_REDIS_CA_FILE",
    "SDLC_REDIS_PASSWORD",
    "SDLC_VIA_GATEWAY_URL",
    "SDLC_PUBLIC_API_SERVICE_ID",
}

# Passwords and tokens. None is kept in GitHub or in the cluster: the pods read each one from OCI
# Vault when they start. A GitHub variable of one of these names is refused (it is shown in plain text).
SECRET_KEYS = {
    "POSTGRES_PASSWORD",
    "CORE_DB_PASSWORD",
    "KB_DB_PASSWORD",
    "KB_MIGRATION_DB_PASSWORD",
    "DATABASE_URL",
    "REDIS_PASSWORD",
    "ADMIN_INITIAL_PASSWORD",
    "SESSION_SECRET",
    "ENTRA_CLIENT_SECRET",
    "KB_JWT_SECRET",
    "SMTP_PASSWORD",
}

# Always read from Vault on Kubernetes, whatever .env.example has: Core (Temporal) has a PostgreSQL
# of its own in the cluster, with a password of its own.
ALWAYS_IN_VAULT = {"CORE_DB_PASSWORD"}

# Read only by the pods that need them. Every other secret goes to Aegis's own pods (backend,
# worker, celery-worker, celery-beat, signals).
KB_ONLY = {"KB_DB_PASSWORD", "KB_MIGRATION_DB_PASSWORD"}
CORE_ONLY = {"CORE_DB_PASSWORD"}

# Key files, also from Vault, written into an in-memory volume at /run/secrets/aegis when a pod
# starts (ACTION_SIGNING_KEY_FILE, INTEGRATION_KEYS_FILE): file name -> Vault name.
KEY_FILES = {
    "action-signing.pem": "ACTION-SIGNING-KEY",
    "integrations.key": "INTEGRATIONS-KEY",
}
KEYS_DIR = "/run/secrets/aegis"

# GitHub variables (not in .env.example) saying where the secrets are.
VAULT_OCID = "OCI_VAULT_OCID"  # required: the vault's OCID
VAULT_PREFIX = "OCI_SECRET_PREFIX"  # the RITE <CDB>-<PDB>- prefix of every name; may be left out
VAULT_REGION = "OCI_REGION"  # the vault's region; left out, the server's own
VAULT_OPTIONAL = "VAULT_OPTIONAL_SECRETS"  # secrets .env.example leaves empty that are set in Vault
_PREFIX = re.compile(r"^[A-Za-z0-9_.-]*$")

# The database's CA certificate (public, but a multi-line file), kept as a GitHub secret.
DB_CA = "POSTGRES_CA_PEM"

# The GitHub secrets the deploy job hands to `render`; the workflow must pass each one (check
# verifies), and no other: the old ones of SECRET_KEYS and the key files now live in Vault.
# (The images come from GitHub's registry with each deploy job's own GITHUB_TOKEN: no registry
# login is a setting.)
DEPLOY_SECRETS = [DB_CA]
RETIRED_GITHUB_SECRETS = sorted(SECRET_KEYS) + [
    "ACTION_SIGNING_KEY_PEM",
    "INTEGRATIONS_KEY",
    "DOCKERHUB_TOKEN",
    "DOCKERHUB_PULL_TOKEN",
]


# The settings file (see the module's docstring).
SETTINGS_FILE = "SETTINGS_FILE"  # GitHub variable: the encrypted file's path on the server
# Beside it, the server's own note of where the vault is (not secret; root:github-runner, mode 640).
# With the settings file, the deploy reads these three from it, so GitHub needn't hold them.
SERVER_CONF = "settings.conf"
SERVER_VAULT_KEYS = (VAULT_OCID, VAULT_PREFIX, VAULT_REGION)
AGE_KEY = "SETTINGS-AGE-KEY"  # the age key's Vault name, without the prefix
AGE_KEY_ENV = "SETTINGS_AGE_KEY"  # where aegis-vault-start puts it for `apply`
AGE_BEGIN = "-----BEGIN AGE ENCRYPTED FILE-----"
AGE_END = "-----END AGE ENCRYPTED FILE-----"
AGE_MAGIC = b"age-encryption.org/v1\n"
MAX_ENCRYPTED = 256 * 1024  # far above any settings file; a ConfigMap holds at most 1 MiB
# The Secrets `apply` writes (made empty, and only updatable, by make-deployer.sh's Role aegis-settings)
SETTINGS_SECRETS = ("aegis-config", "aegis-kb-env", "aegis-core-env")
KB_MIGRATE_KEY = "KB_MIGRATE_VAULT_SECRETS"  # in aegis-kb-env: kb-migrate's VAULT_SECRETS (kb.yaml)
# One settings file per environment serves the four repositories deployed there, one [section] each;
# each repository's deploy reads only its own (SETTINGS.md, "The settings file").
SECTION = "aegisrite-service"
SECTIONS = ("aegisrite-service", "aegisrite-web", "aegis-sdlc-publicapi", "aegis-sdlc-service")
_SECTION_LINE = re.compile(r"^\[([a-z0-9][a-z0-9-]*)\]$")


class SettingsFileError(Exception):
    """The settings file or its key is wrong; the message never holds a setting or the key."""


def vault_name(key):
    """A setting's secret name in Vault, without the prefix: POSTGRES_PASSWORD -> POSTGRES-PASSWORD."""
    return key.replace("_", "-")


def _pairs(mapping):
    """ENV=NAME (or /path=NAME) pairs, as aegis-vault-start reads them."""
    return " ".join(f"{k}={v}" for k, v in sorted(mapping.items()))


def _secrets_in_vault(example, optional):
    """Setting -> Vault name (without the prefix) of every secret the chart reads from Vault."""
    return {
        key: vault_name(key)
        for key in example.all
        if key in SECRET_KEYS and (key in ALWAYS_IN_VAULT or key in optional or example.active.get(key, "") != "")
    }


def _vault_values(vars_, prefix, in_vault):
    """settings.vault, without kbMigrate (which login migrates kb depends on the settings)."""
    jwt = in_vault["KB_JWT_SECRET"]
    return {
        "ocid": vars_[VAULT_OCID],
        "prefix": prefix,
        "region": vars_.get(VAULT_REGION) or "",
        # VAULT_SECRETS of each kind of pod (sdk/vault-start): ENV_VAR=NAME pairs, names only
        "backend": _pairs({k: n for k, n in in_vault.items() if k not in KB_ONLY | CORE_ONLY}),
        "kb": _pairs({"PGPASSWORD": in_vault["KB_DB_PASSWORD"], "AEGIS_KB_JWT_SECRET": jwt}),
        # VAULT_FILES: /path=NAME pairs
        "keyFiles": _pairs({f"{KEYS_DIR}/{f}": n for f, n in KEY_FILES.items()}),
        "redisPassword": in_vault["REDIS_PASSWORD"],
        "coreDbPassword": in_vault["CORE_DB_PASSWORD"],
        # every one, for the check before an upgrade (templates/vault-check.yaml)
        "names": sorted(set(in_vault.values()) | set(KEY_FILES.values())),
    }


_ACTIVE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
_COMMENTED = re.compile(r"^# ?([A-Z][A-Z0-9_]*)=")


class EnvKeys:
    """An .env file's keys: those set (with their values) and those only shown commented out."""

    def __init__(self, active, commented):
        self.active = active  # key -> value, in file order
        self.commented = commented  # keys, in file order, not also active

    @property
    def all(self):
        return list(self.active) + self.commented


def _unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def parse_env_text(text):
    active = {}
    commented = []
    for raw in text.splitlines():
        line = raw.rstrip("\r\n")
        m = _ACTIVE.match(line)
        if m:
            active[m.group(1)] = _unquote(m.group(2))
            continue
        m = _COMMENTED.match(line)
        if m and m.group(1) not in commented:
            commented.append(m.group(1))
    return EnvKeys(active, [k for k in commented if k not in active])


def parse_env_file(path):
    with open(path, encoding="utf-8") as f:
        return parse_env_text(f.read())


def build(example, vars_, secrets):
    """Returns (values, errors); values is {"settings": {...}} for the Helm chart."""
    errors = []
    config = {}
    in_vault = {}  # setting -> its Vault name (without the prefix)
    optional = set((vars_.get(VAULT_OPTIONAL) or "").split())
    for key in sorted(optional - SECRET_KEYS):
        errors.append(f"{VAULT_OPTIONAL} names {key}, which is not a password or token setting")

    prefix = vars_.get(VAULT_PREFIX) or ""
    if not _PREFIX.match(prefix):
        errors.append(f"{VAULT_PREFIX} may hold only letters, digits, '-', '_' and '.'")
    if not vars_.get(VAULT_OCID):
        errors.append(f"missing variable {VAULT_OCID} (the OCID of the OCI Vault that holds the secrets)")

    for key in example.all:
        if key in IGNORED:
            continue
        if key in SECRET_KEYS:
            if key in vars_:
                errors.append(
                    f"{key} is a password or token: delete the variable and keep it in OCI Vault as {prefix}{vault_name(key)}"
                )
            if key in ALWAYS_IN_VAULT or key in optional or example.active.get(key, "") != "":
                in_vault[key] = vault_name(key)
            elif key in example.active:
                config[key] = ""  # not used here: empty, as .env.example leaves it
            continue
        value = vars_.get(key)
        if value is None:
            if key not in example.active:
                continue  # optional: commented out in .env.example
            if example.active[key] != "":
                errors.append(f"missing variable {key}")
                continue
            value = ""
        config[key] = str(value)

    def val(key, default=None):
        return config.get(key, default)

    ca = secrets.get(DB_CA)
    if val("POSTGRES_SSLROOTCERT") and not ca:
        errors.append(f"POSTGRES_SSLROOTCERT is set, so the secret {DB_CA} (the CA certificate) is needed")


    for key in ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "KB_DB_PASSWORD", "KB_JWT_SECRET"):
        if key not in in_vault:
            errors.append(f".env.example no longer sets {key}: the chart needs it")

    if errors:
        return None, errors

    # The knowledge base's settings, as x-kb-env in docker/docker-compose.yml builds them, but with
    # no password in the URLs: asyncpg takes it from PGPASSWORD, which kb's pods read from Vault.
    sslmode = val("POSTGRES_SSLMODE") or "disable"
    host, port = val("POSTGRES_HOST"), val("POSTGRES_PORT")
    kb_db = val("KB_DB_NAME")
    kb_user = val("KB_DB_USER") or "aegis_kb"
    mig_user = val("KB_MIGRATION_DB_USER") or val("POSTGRES_USER")
    if "KB_MIGRATION_DB_PASSWORD" in in_vault:
        mig_secret = in_vault["KB_MIGRATION_DB_PASSWORD"]
    elif mig_user == kb_user:  # one login owns kb's tables and runs it (FORCE row-level security)
        mig_secret = in_vault["KB_DB_PASSWORD"]
    else:
        mig_secret = in_vault["POSTGRES_PASSWORD"]

    def pg_url(user):
        return "postgresql+asyncpg://{}@{}:{}/{}?ssl={}".format(quote(user, safe=""), host, port, kb_db, sslmode)

    kb_env = {
        "AEGIS_KB_ENV": val("KB_ENV"),
        "AEGIS_KB_LOG_LEVEL": val("KB_LOG_LEVEL"),
        "AEGIS_KB_DATABASE_URL": pg_url(kb_user),
        "AEGIS_KB_MIGRATION_DATABASE_URL": pg_url(mig_user),
        "PGSSLROOTCERT": val("POSTGRES_SSLROOTCERT", ""),
        "AEGIS_KB_DB_SCHEMA": val("KB_DB_SCHEMA", ""),
        "AEGIS_KB_PGVECTOR_SCHEMA": val("KB_DB_SCHEMA") or "public",
        "AEGIS_KB_QDRANT_URL": val("KB_QDRANT_BASE_URL", ""),
        "AEGIS_KB_EMBED_URL": val("KB_EMBED_BASE_URL"),
        "AEGIS_KB_EMBED_MODEL": val("KB_EMBED_MODEL"),
        "AEGIS_KB_EMBED_VERSION": val("KB_EMBED_VERSION"),
        "AEGIS_KB_EMBED_DIM": val("KB_EMBED_DIM"),
        "AEGIS_KB_RERANK_ENABLED": val("KB_RERANK_ENABLED"),
        "AEGIS_KB_MIN_DENSE_SCORE": val("KB_MIN_DENSE_SCORE"),
        "AEGIS_KB_JWT_ISSUER": val("KB_JWT_ISSUER"),
        "AEGIS_KB_JWT_AUDIENCE": val("KB_JWT_AUDIENCE"),
        "AEGIS_KB_FS_ALLOWED_ROOTS": '["/packs"]',
        "AEGIS_KB_PLUGINS": val("KB_PLUGINS", ""),
        "AEGIS_KB_VECTOR_BACKEND": val("KB_VECTOR_BACKEND"),
        "AEGIS_KB_EMBED_BACKEND": val("KB_EMBED_BACKEND"),
        "AEGIS_KB_RERANK_BACKEND": val("KB_RERANK_BACKEND"),
        "AEGIS_KB_OBJECT_BACKEND": val("KB_OBJECT_BACKEND"),
    }
    # Core (Temporal auto-setup) on its own PostgreSQL in the cluster (the chart's core-db), which it
    # owns: it creates its two databases itself. Pod to pod on one node, so no TLS.
    core_env = {
        "DB": "postgres12",
        "DB_PORT": "5432",
        "POSTGRES_SEEDS": "core-db",
        "POSTGRES_USER": val("CORE_DB_USER") or "temporal",
        "SKIP_DB_CREATE": "false",
        "DBNAME": val("CORE_DB"),
        "VISIBILITY_DBNAME": val("CORE_VISIBILITY_DB"),
        "DEFAULT_NAMESPACE": val("CORE_NAMESPACE"),
        "DYNAMIC_CONFIG_FILE_PATH": "config/dynamicconfig/development-sql.yaml",
        "POSTGRES_SSLMODE": "disable",
    }

    vault = _vault_values(vars_, prefix, in_vault)
    vault["kbMigrate"] = _pairs({"PGPASSWORD": mig_secret, "AEGIS_KB_JWT_SECRET": in_vault["KB_JWT_SECRET"]})
    settings = {
        "config": dict(sorted(config.items())),
        "vault": vault,
        "kbEnv": kb_env,
        "coreEnv": core_env,
        "dbCa": {"ca.pem": ca if ca.endswith("\n") else ca + "\n"} if ca else {},
    }
    return {"settings": settings}, []


def build_file(example, vars_, secrets, encrypted):
    """With the settings file: (values, errors). The values hold the ciphertext and the Vault names,
    not a single setting: `apply` decrypts and checks them in the cluster."""
    errors = []
    optional = set((vars_.get(VAULT_OPTIONAL) or "").split())
    for key in sorted(optional - SECRET_KEYS):
        errors.append(f"{VAULT_OPTIONAL} names {key}, which is not a password or token setting")
    prefix = vars_.get(VAULT_PREFIX) or ""
    if not _PREFIX.match(prefix):
        errors.append(f"{VAULT_PREFIX} may hold only letters, digits, '-', '_' and '.'")
    if not vars_.get(VAULT_OCID):
        errors.append(
            f"missing {VAULT_OCID} (the OCID of the OCI Vault that holds the secrets): set it in "
            f"{SERVER_CONF} beside the settings file, or as a GitHub variable"
        )
    # One source per setting: a GitHub variable beside the file would be silently ignored.
    for key in example.all:
        if key in IGNORED or key not in vars_:
            continue
        if key in SECRET_KEYS:
            errors.append(f"{key} is a password or token: delete the variable and keep it in OCI Vault as {prefix}{vault_name(key)}")
        else:
            errors.append(f"{key} is a setting, and with {SETTINGS_FILE} set it belongs in the settings file: delete the variable")
    try:
        check_encrypted(encrypted)
    except SettingsFileError as e:
        errors.append(str(e))
    in_vault = _secrets_in_vault(example, optional)
    for key in ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "KB_DB_PASSWORD", "KB_JWT_SECRET"):
        if key not in in_vault:
            errors.append(f".env.example no longer sets {key}: the chart needs it")
    if errors:
        return None, errors
    vault = _vault_values(vars_, prefix, in_vault)
    vault["ageKey"] = AGE_KEY
    vault["optional"] = " ".join(sorted(optional))
    vault["names"] = sorted(set(vault["names"]) | {AGE_KEY})
    ca = secrets.get(DB_CA)
    settings = {
        "mode": "file",
        "encrypted": encrypted,
        "vault": vault,
        "dbCa": {"ca.pem": ca if ca.endswith("\n") else ca + "\n"} if ca else {},
    }
    return {"settings": settings}, []


def _dearmor(text):
    """An armored age file (`age --armor`) to its bytes. Raises SettingsFileError."""
    lines = [line.strip() for line in text.strip().splitlines()]
    if len(lines) < 3 or lines[0] != AGE_BEGIN or lines[-1] != AGE_END:
        raise SettingsFileError(f"the settings file is not an armored age file: encrypt it with `age --armor` ({AGE_BEGIN} ...)")
    try:
        data = base64.b64decode("".join(lines[1:-1]), validate=True)
    except (binascii.Error, ValueError):
        raise SettingsFileError("the settings file's armor is damaged (not base64)") from None
    if not data.startswith(AGE_MAGIC):
        raise SettingsFileError("the settings file is not age-encrypted (no age-encryption.org/v1 header)")
    return data


def check_encrypted(text):
    """What can be checked without the key: an armored age file of a sensible size."""
    if not text or not text.strip():
        raise SettingsFileError("the settings file is empty")
    if len(text.encode("utf-8")) > MAX_ENCRYPTED:
        raise SettingsFileError(f"the settings file is larger than {MAX_ENCRYPTED // 1024} KiB")
    _dearmor(text)


def _age_identity(key_text):
    for line in key_text.splitlines():
        line = line.strip()
        if line.startswith("AGE-SECRET-KEY-1"):
            return line
    raise SettingsFileError(f"the key read from OCI Vault ({AGE_KEY}) is not an age key (AGE-SECRET-KEY-1...)")


def decrypt_settings(armored, key_text, pyrage=None):
    """The settings file's text. Raises SettingsFileError; never says anything about the content."""
    if pyrage is None:
        try:
            import pyrage  # in the backend image (backend/requirements.txt), not on the runner
        except ImportError:
            raise SettingsFileError("pyrage is not installed: run `apply` in the backend image") from None
    data = _dearmor(armored)
    try:
        identity = pyrage.x25519.Identity.from_str(_age_identity(key_text))
    except SettingsFileError:
        raise
    except Exception:
        raise SettingsFileError(f"the key read from OCI Vault ({AGE_KEY}) is not a valid age key") from None
    try:
        plain = pyrage.decrypt(data, [identity])
    except Exception:
        raise SettingsFileError(
            f"the settings file can't be opened with the key in OCI Vault ({AGE_KEY}): "
            "was it encrypted to that key's public key (age-keygen -y)?"
        ) from None
    try:
        return plain.decode("utf-8")
    except UnicodeDecodeError:
        raise SettingsFileError("the decrypted settings file is not UTF-8 text") from None


def section_text(text, name):
    """The lines of one [section] of the decrypted settings file (a section may appear more than once,
    but each setting only once in it, as sdlc_settings.py and gateway_settings.py also require). Raises
    SettingsFileError if there is none, if a setting comes before the first section line, or if the
    section sets a setting twice (the later line would otherwise win unseen)."""
    current, lines, seen = None, [], set()
    first_line, twice = {}, []  # key -> its line; "line N: KEY ..." for each repeat
    for number, raw in enumerate(text.splitlines(), 1):
        m = _SECTION_LINE.match(raw.strip())
        if m:
            current = m.group(1)
            seen.add(current)
            continue
        if current is None:
            if _ACTIVE.match(raw.rstrip("\r\n")):
                raise SettingsFileError(f"line {number} of the settings file is a setting before any [section] line")
            continue
        if current == name:
            setting = _ACTIVE.match(raw.rstrip("\r\n"))
            if setting:
                key = setting.group(1)
                if key in first_line:
                    twice.append(f"line {number}: {key} (first set on line {first_line[key]})")
                else:
                    first_line[key] = number
            lines.append(raw)
    if name not in seen:
        raise SettingsFileError(f"the settings file has no [{name}] section")
    if twice:
        raise SettingsFileError(f"[{name}] sets a setting twice; keep one line for each: " + "; ".join(twice))
    return "\n".join(lines) + "\n"


def settings_file_errors(example, local):
    """Keys of a decrypted settings file that can't be right; the rest is build()'s to check."""
    known = set(example.all)
    errors = []
    for key in local.active:
        if key not in known:
            errors.append(f"{key} is not a setting .env.example lists (a typo?)")
        elif key in IGNORED:
            errors.append(f"{key} is not read from the settings file (the deploy sets it, or nothing on a server uses it): delete it")
    return errors


class KubeSecrets:
    """Replaces whole Secrets in this pod's namespace through the Kubernetes API, as this pod's
    service account (only `update` on the settings Secrets: make-deployer.sh's Role aegis-settings)."""

    SA = "/var/run/secrets/kubernetes.io/serviceaccount"

    def __init__(self, base, namespace, token, cafile, urlopen=urllib.request.urlopen):
        self.base, self.namespace, self.token, self.cafile, self._urlopen = base, namespace, token, cafile, urlopen

    @classmethod
    def from_service_account(cls):
        host = os.environ.get("KUBERNETES_SERVICE_HOST") or "kubernetes.default.svc"
        port = os.environ.get("KUBERNETES_SERVICE_PORT") or "443"
        if ":" in host:
            host = f"[{host}]"
        try:
            with open(os.path.join(cls.SA, "token"), encoding="utf-8") as f:
                token = f.read().strip()
            with open(os.path.join(cls.SA, "namespace"), encoding="utf-8") as f:
                namespace = f.read().strip()
        except OSError:
            raise SettingsFileError("no service-account token in this pod (settings-apply.yaml mounts it)") from None
        return cls(f"https://{host}:{port}", namespace, token, os.path.join(cls.SA, "ca.crt"))

    def put(self, name, data):
        body = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {
                "name": name,
                "namespace": self.namespace,
                "labels": {"app.kubernetes.io/part-of": "aegis", "app.kubernetes.io/managed-by": "aegis-settings"},
            },
            "data": {k: base64.b64encode(str(v).encode("utf-8")).decode("ascii") for k, v in data.items()},
        }
        url = f"{self.base}/api/v1/namespaces/{quote(self.namespace, safe='')}/secrets/{quote(name, safe='')}"
        request = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="PUT",  # a replace without resourceVersion: unconditional, the whole Secret
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json", "Accept": "application/json"},
        )
        context = ssl.create_default_context(cafile=self.cafile) if self.cafile else None
        hints = {
            403: "this pod's service account may not update it (make-deployer.sh, Role aegis-settings)",
            404: "it doesn't exist yet (make-deployer.sh makes it, empty)",
        }
        try:
            with self._urlopen(request, context=context, timeout=30) as response:
                response.read()
        except urllib.error.HTTPError as e:
            hint = hints.get(e.code)
            raise SettingsFileError(f"Secret {name}: the Kubernetes API answered {e.code}" + (f": {hint}" if hint else "")) from None
        except urllib.error.URLError as e:
            raise SettingsFileError(f"Secret {name}: the Kubernetes API can't be reached ({e.reason})") from None


def apply_settings(example, armored, key_text, environ, writer, pyrage=None):
    """Decrypts, checks and writes the settings; returns (count of settings, errors)."""
    try:
        local = parse_env_text(section_text(decrypt_settings(armored, key_text, pyrage), SECTION))
    except SettingsFileError as e:
        return 0, [str(e)]
    errors = settings_file_errors(example, local)
    vars_ = dict(local.active)
    for name in (VAULT_OCID, VAULT_PREFIX, VAULT_REGION, VAULT_OPTIONAL):
        if environ.get(name):
            vars_[name] = environ[name]
    # The CA itself is aegis-db-ca (from GitHub's secret); here only whether there is one matters.
    secrets = {DB_CA: "present"} if environ.get("HAS_DB_CA") == "true" else {}
    values, build_errors = build(example, vars_, secrets)
    errors += build_errors
    if errors:
        return 0, errors
    s = values["settings"]
    kb_env = dict(s["kbEnv"])
    kb_env[KB_MIGRATE_KEY] = s["vault"]["kbMigrate"]
    try:
        for name, data in zip(SETTINGS_SECRETS, (s["config"], kb_env, s["coreEnv"])):
            writer.put(name, data)
    except SettingsFileError as e:
        return 0, [str(e)]
    return len(s["config"]), []


# The settings whose .env.example value (written for Docker on a laptop) must change on a server
# (SETTINGS.md, section 3); marked in the settings file's template.
SERVER_SPECIFIC = {
    "APP_ENV",
    "ADMIN_EMAIL",
    "ADMIN_NAME",
    "CORS_ALLOWED_ORIGINS",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_DB",
    "POSTGRES_USER",
    "POSTGRES_SSLMODE",
    "POSTGRES_SCHEMA",
    "KB_DB_NAME",
    "KB_DB_SCHEMA",
    "KB_VECTOR_BACKEND",
    "KAFKA_CLUSTER_ID",
    "SDLC_INBOUND_JWKS_URL",
    "SDLC_SERVICE_URL",
    "CONSOLE_BASE_URL",
}
# The settings whose .env.example value is left out of the settings file's template (KEY= or '# KEY='):
# a laptop's value there would be copied to a server unnoticed, so each server fills them in itself.
TEMPLATE_BLANK = {
    "POSTGRES_USER",
    "POSTGRES_DB",
    "POSTGRES_HOST",
    "POSTGRES_PORT",
    "POSTGRES_SSLMODE",
    "CORE_DB_USER",
    "KB_DB_USER",
    "REDIS_PORT",
    "ADMIN_EMAIL",
    "ADMIN_NAME",
    "PASSWORD_MIN_LENGTH",
    "SDLC_CLIENT_ID",
    "SDLC_SERVICE_ID",
    "KAFKA_CLUSTER_ID",
    "KB_BASE_URL",
    "KB_JWT_ISSUER",
    "KB_JWT_AUDIENCE",
    "KB_QDRANT_BASE_URL",
    "KB_EMBED_BASE_URL",
    "OPA_URL",
}
TEMPLATE = os.path.join(ROOT, ".github", "deploy", "settings-file.example.env")
_SECTION = re.compile(r"^# --- .* ---$")


def settings_template(example_path):
    """The settings file's template: .env.example's settings that go in the file, in its order, with
    its sections and explanations; secrets replaced by where they are; unused settings left out."""
    out = [
        "# The settings file's template for aegisrite-service: every setting of its [aegisrite-service] section.",
        "# Generated from .env.example by `aegis_env.py settings-template` (CI checks it is current): don't",
        "# edit it here. Guide: .github/deploy/SETTINGS-FILE-GUIDE.md. The environment's one settings file also",
        "# holds the [aegisrite-web], [aegis-sdlc-publicapi] and [aegis-sdlc-service] sections, each read only",
        "# by that repository's deploy.",
        "#",
        "# - KEY=value lines: required. Keep them all; the value here is .env.example's (Docker on a laptop),",
        "#   or empty where the server must set its own.",
        "# - '# KEY=' lines: optional. Remove the '# ' to set one; left as they are, they stay unset.",
        "# - [server]: the value must change on a server (SETTINGS.md, section 3).",
        "# - [secret]: never in this file; it is in OCI Vault and the deploy refuses it here.",
        "# One line per setting, no quotes needed, nothing after the value on the same line.",
        "",
        f"[{SECTION}]",
    ]
    section, section_done, pending = None, False, []
    with open(example_path, encoding="utf-8") as f:
        raw_lines = [line.rstrip("\r\n") for line in f]
    for line in raw_lines:
        if _SECTION.match(line):
            section, section_done, pending = line, False, []
            continue
        if not line.strip():
            pending = []
            continue
        m = _ACTIVE.match(line) or _COMMENTED.match(line)
        if not m:
            if line.startswith("#"):
                pending.append(line)
            continue
        key = m.group(1)
        if key in IGNORED:
            pending = []
            continue
        if not section_done:
            out += ["", section or "# --- Settings ---"]
            section_done = True
        if key in SECRET_KEYS:
            out.append(f"# [secret] {key}: in OCI Vault as <OCI_SECRET_PREFIX>{vault_name(key)}, never here")
            pending = []
            continue
        out += pending
        pending = []
        if key in SERVER_SPECIFIC:
            out.append("# [server]")
        if key in TEMPLATE_BLANK:
            line = f"# {key}=" if line.startswith("#") else f"{key}="
        out.append(line)
    return "\n".join(out) + "\n"


def needed_in_vault(example, optional=()):
    """Every Vault name (without the prefix) the chart reads, in a stable order."""
    names = {vault_name(k) for k in SECRET_KEYS if k in ALWAYS_IN_VAULT or k in optional or example.active.get(k, "") != ""}
    return sorted(names | set(KEY_FILES.values()))


def _write_private(path, values):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    # A file that was already there keeps its mode otherwise.
    if hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(values, f, indent=2, sort_keys=True)


def _fail(errors):
    prefix = "::error::" if os.environ.get("GITHUB_ACTIONS") else "error: "
    for e in errors:
        print(prefix + e, file=sys.stderr)
    sys.exit(1)


def cmd_check(args):
    example = parse_env_file(args.example)
    keys = set(example.all)
    problems = []
    for name, group in (("IGNORED", IGNORED), ("SECRET_KEYS", SECRET_KEYS)):
        for key in sorted(group - keys):
            problems.append(f"{name} lists {key}, which .env.example no longer has")
    for key in sorted(IGNORED & SECRET_KEYS):
        problems.append(f"{key} is in both IGNORED and SECRET_KEYS")
    # The deploy job passes each GitHub secret the render needs by name, and none of the secrets
    # that now live in Vault: one passed would mean a copy is still kept in GitHub.
    with open(args.workflow, encoding="utf-8") as f:
        workflow = f.read()

    def passes(name):
        return f"secrets.{name} " in workflow or f"secrets.{name}}}" in workflow

    # The settings file's template matches .env.example.
    try:
        with open(TEMPLATE, encoding="utf-8") as f:
            current = f.read()
    except OSError:
        current = None
    if current != settings_template(args.example):
        problems.append(
            f"{os.path.relpath(TEMPLATE, ROOT)} is not current: run "
            f"`python3 .github/deploy/scripts/aegis_env.py settings-template` and commit it"
        )
    # The server's edit script refuses secrets by this same list.
    edit_script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "aegis-settings-edit.sh")
    with open(edit_script, encoding="utf-8") as f:
        m = re.search(r'^SECRET_KEYS="([A-Z0-9_ ]*)"$', f.read(), re.M)
    if not m or sorted(m.group(1).split()) != sorted(SECRET_KEYS):
        problems.append("aegis-settings-edit.sh's SECRET_KEYS must be this script's SECRET_KEYS: " + " ".join(sorted(SECRET_KEYS)))
    where = os.path.relpath(args.workflow, ROOT)
    for name in DEPLOY_SECRETS:
        if not passes(name):
            problems.append(f"{where} doesn't pass secrets.{name} to the deploy")
    for name in RETIRED_GITHUB_SECRETS:
        if passes(name):
            problems.append(f"{where} passes secrets.{name}: it is read from OCI Vault, keep no copy in GitHub")
    if problems:
        _fail(problems)
    passed = [k for k in example.all if k not in IGNORED]
    print(
        f"{len(keys)} settings in .env.example: {len(passed)} sent to the cluster "
        f"({len([k for k in passed if k in SECRET_KEYS])} of them secrets, read from OCI Vault), "
        f"{len(keys) - len(passed)} not used on Kubernetes"
    )
    sample_vault = {VAULT_OCID: "ocid1.vault.oc1.ap-hyderabad-1.sample", VAULT_PREFIX: "CDB-PDB-"}
    if args.sample:
        vars_ = {k: v for k, v in example.active.items() if k not in SECRET_KEYS and v != ""}
        vars_.update(sample_vault)
        values, errors = build(example, vars_, {})
        if errors:
            _fail(errors)
        _write_private(args.sample, values)
        print(f"sample values written to {args.sample}")
    if args.sample_file:
        # Well-formed, not decryptable: the chart never decrypts, the hook in the cluster does.
        body = base64.b64encode(AGE_MAGIC + b"-> X25519 sample\nsample\n").decode("ascii")
        armored = "\n".join([AGE_BEGIN] + [body[i : i + 64] for i in range(0, len(body), 64)] + [AGE_END]) + "\n"
        values, errors = build_file(example, sample_vault, {}, armored)
        if errors:
            _fail(errors)
        _write_private(args.sample_file, values)
        print(f"sample values (settings file) written to {args.sample_file}")


def cmd_render(args):
    example = parse_env_file(args.example)
    try:
        vars_ = json.loads(os.environ.get("VARS_JSON") or "{}")
    except ValueError as e:
        _fail([f"VARS_JSON is not JSON: {e}"])
    # An unset GitHub secret arrives as an empty string: treat it as missing.
    secrets = {name: os.environ[name] for name in DEPLOY_SECRETS if os.environ.get(name)}
    settings_file = vars_.get(SETTINGS_FILE) or ""
    if settings_file:
        _render_file(args, example, vars_, secrets, settings_file)
        return
    values, errors = build(example, vars_, secrets)
    if errors:
        _fail([f"{e} (GitHub > Settings > Environments > {args.environment})" for e in errors])
    _write_private(args.out, values)
    s = values["settings"]
    names = needed_in_vault(example, set((vars_.get(VAULT_OPTIONAL) or "").split()))
    print(
        f"settings ready: {len(s['config'])} variables; the pods read {len(names)} secrets from OCI Vault "
        f"({s['vault']['prefix']}<NAME>): " + ", ".join(names)
    )


def server_vault(settings_path, keys=SERVER_VAULT_KEYS):
    """Where the vault is, from settings.conf beside the settings file: ({name: value}, errors) for
    OCI_VAULT_OCID, OCI_SECRET_PREFIX and OCI_REGION. No settings.conf: nothing, and the GitHub
    variables say where the vault is, as before. Its other lines (if any) are not the deploy's."""
    path = os.path.join(os.path.dirname(settings_path), SERVER_CONF)
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read(64 * 1024)
    except FileNotFoundError:
        return {}, []
    except OSError as e:
        return {}, [
            f"{path} can't be read on this server: {e.strerror} (make it root:github-runner, mode 640: SERVER-SETUP.md, step 9)"
        ]
    found = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key in keys:
            found[key] = _unquote(value.strip())
    return {k: v for k, v in found.items() if v}, []


def with_server_vault(vars_, settings_path):
    """The GitHub variables, with where the vault is taken from the server's settings.conf:
    (variables, errors). One place per value: the same name set in GitHub too is refused."""
    conf, errors = server_vault(settings_path)
    merged = dict(vars_)
    for key, value in conf.items():
        if vars_.get(key):
            errors.append(f"{key} is set on this server ({SERVER_CONF} beside the settings file): delete the GitHub variable")
        merged[key] = value
    return merged, errors


def _render_file(args, example, vars_, secrets, path):
    try:
        with open(path, encoding="utf-8") as f:
            encrypted = f.read(MAX_ENCRYPTED + 1)
    except OSError as e:
        _fail([f"the settings file {path} ({SETTINGS_FILE}) can't be read on this server: {e.strerror} (SERVER-SETUP.md, step 9)"])
    vars_, errors = with_server_vault(vars_, path)
    values, build_errors = build_file(example, vars_, secrets, encrypted)
    errors += build_errors
    if errors:
        _fail([f"{e} ({path}; GitHub > Settings > Environments > {args.environment})" for e in errors])
    _write_private(args.out, values)
    v = values["settings"]["vault"]
    print(
        f"settings ready: the encrypted settings file {path} ({len(encrypted)} bytes; decrypted in the cluster by "
        f"settings-apply); the pods read {len(v['names'])} secrets from OCI Vault ({v['prefix']}<NAME>): " + ", ".join(v["names"])
    )


def cmd_apply(args):
    key_text = os.environ.get(AGE_KEY_ENV, "")
    if not key_text.strip():
        _fail([f"{AGE_KEY_ENV} is empty: aegis-vault-start reads it from OCI Vault ({AGE_KEY}) before this runs"])
    example = parse_env_file(args.example)
    try:
        with open(args.encrypted, encoding="utf-8") as f:
            armored = f.read()
        writer = KubeSecrets.from_service_account()
    except (OSError, SettingsFileError) as e:
        _fail([str(e)])
    count, errors = apply_settings(example, armored, key_text, os.environ, writer)
    if errors:
        _fail([f"{e} (the settings file)" for e in errors])
    print(f"settings applied: {count} settings, written to the Secrets " + ", ".join(SETTINGS_SECRETS))


# --- Docker Compose on a RITE application server (docker/SERVER-DEPLOY.md, docker/server/) ---
# The service `aegis` (applmgr's systemd user unit) runs aegis-start.sh at every start: rite-secret reads the secrets
# named in config/aegis.env into its environment and writes the key files into the service's runtime folder (memory);
# then `docker-env` (standard library only) checks the plain settings file's [aegisrite-service] section and writes
# compose.env beside the key files, for docker/docker-compose.yml with docker-compose.server.yml.
# Settings the settings file can't hold (IGNORED) that Compose interpolates: the host ports and the TEI memory limit,
# at .env.example's values. Only FRONTEND_PORT is published on the server; it comes from config/aegis.env.
DOCKER_HOST_KEYS = (
    "FRONTEND_PORT",
    "BACKEND_PORT",
    "POSTGRES_HOST_PORT",
    "REDIS_HOST_PORT",
    "KAFKA_PORT",
    "KAFKA_UI_PORT",
    "CORE_GRPC_PORT",
    "CORE_UI_PORT",
    "OPA_PORT",
    "KB_HOST_PORT",
    "QDRANT_HOST_PORT",
    "KB_TEI_MEM",
)
DOCKER_PUBLISHED = ("FRONTEND_PORT",)  # from config/aegis.env: a port of the server's register
DOCKER_PORTS = range(17000, 18000)  # the RITE standard's application ports, on 127.0.0.1
# What docker/docker-compose.server.yml runs: <image>:backend-<tag>, <image>:kb-<tag>, <web image>:<web tag>.
DOCKER_IMAGE_KEYS = ("AEGIS_SERVER_IMAGE", "AEGIS_SERVER_TAG", "AEGIS_SERVER_WEB_IMAGE", "AEGIS_SERVER_WEB_TAG")
DOCKER_SECRETS_DIR = "AEGIS_SECRETS_DIR"  # the key files' folder, mounted by docker-compose.server.yml
_DOCKER_VALUE = re.compile(r"^[^'\r\n]*$")
_PEM = re.compile(r"^-----BEGIN ([A-Z0-9 ]+)-----(.*?)-----END \1-----$", re.S)


def pem_text(text):
    """A PEM block with its line breaks back (rite-secret returns every value on one line); other text unchanged."""
    m = _PEM.match(text.strip())
    if not m:
        return text
    body = re.sub(r"\s+", "", m.group(2))
    lines = "\n".join(body[i : i + 64] for i in range(0, len(body), 64))
    return f"-----BEGIN {m.group(1)}-----\n{lines}\n-----END {m.group(1)}-----\n"


def docker_env_values(example, section, environ, secrets_dir):
    """compose.env for docker/docker-compose.yml with the server override: ({key: value}, errors).
    section: the [aegisrite-service] text; environ: config/aegis.env's values and the secrets rite-secret read;
    secrets_dir: where the key files are. No value appears in an error."""
    local = parse_env_text(section)
    errors = settings_file_errors(example, local)
    vars_ = dict(local.active)
    vars_[VAULT_OCID] = "rite-secret"  # build() asks for the vault; here rite-secret knows it (/etc/rite-secret.conf)
    values, build_errors = build(example, vars_, {})
    errors += build_errors
    if errors:
        return None, errors
    env = dict(values["settings"]["config"])
    for key in sorted(_secrets_in_vault(example, set())):
        if not environ.get(key):
            errors.append(f"{key} was not read from OCI Vault: name it in VAULT_SECRETS (config/aegis.env)")
    for key in sorted(SECRET_KEYS):
        if environ.get(key):  # the required ones, and any optional one VAULT_SECRETS names (ENTRA_CLIENT_SECRET, …)
            env[key] = environ[key]
    # kb's migrations run as KB_MIGRATION_DB_USER; docker-compose.yml falls back to POSTGRES_PASSWORD
    # for its password, which is wrong when that login is kb's own (as build() decides for Kubernetes).
    kb_user = env.get("KB_DB_USER") or "aegis_kb"
    mig_user = env.get("KB_MIGRATION_DB_USER") or env.get("POSTGRES_USER")
    if not env.get("KB_MIGRATION_DB_PASSWORD") and mig_user == kb_user:
        env["KB_MIGRATION_DB_PASSWORD"] = env.get("KB_DB_PASSWORD", "")
    for key in DOCKER_HOST_KEYS:
        if example.active.get(key, "") == "":
            errors.append(f".env.example no longer sets {key}: the Docker deploy needs it")
        env[key] = example.active.get(key, "")
    for key in DOCKER_PUBLISHED:
        value = environ.get(key, "")
        if not value.isdigit() or int(value) not in DOCKER_PORTS:
            errors.append(f"set {key} in config/aegis.env to a free port of the server's register (17000-17999)")
        env[key] = value
    env["COMPOSE_PROFILES"] = ""  # the database is external; kb on pgvector (no qdrant)
    env["AEGIS_WEB_DIR"] = ".."  # never built here (--no-build); Compose still wants a value
    env[DOCKER_SECRETS_DIR] = secrets_dir
    for key in DOCKER_IMAGE_KEYS:
        if not environ.get(key):
            errors.append(f"missing {key} (config/aegis.env)")
        env[key] = environ.get(key, "")
    if env.get("KB_VECTOR_BACKEND") == "qdrant":
        errors.append("KB_VECTOR_BACKEND=qdrant is not set up for the Docker deploy: use pgvector")
    if env.get("POSTGRES_SSLROOTCERT"):
        errors.append("POSTGRES_SSLROOTCERT is not set up for the Docker deploy: use POSTGRES_SSLMODE=require")
    for key, value in env.items():
        if not _DOCKER_VALUE.match(value):
            errors.append(f"{key}'s value has a quote (') or a line break, which a .env line can't hold")
    if errors:
        return None, errors
    return env, []


def docker_env_text(env):
    """KEY='value' lines: single quotes, so Compose takes '$' and '#' literally."""
    head = "# Written by aegis-start.sh at every start, in the service's runtime folder (memory): never copy it.\n"
    return head + "".join(f"{k}='{v}'\n" for k, v in sorted(env.items()))


def read_plain_settings(path):
    """The Docker deploy's settings file: plain text, never an age-encrypted file. Raises OSError or
    SettingsFileError."""
    with open(path, encoding="utf-8") as f:
        text = f.read(MAX_ENCRYPTED + 1)
    if len(text) > MAX_ENCRYPTED:
        raise SettingsFileError(f"the settings file is larger than {MAX_ENCRYPTED // 1024} KiB")
    if text.lstrip().startswith(AGE_BEGIN):
        raise SettingsFileError(
            "the settings file is encrypted; the Docker deploy reads it plain (it holds no secret): "
            "put the plain file there (docker/SERVER-DEPLOY.md)"
        )
    return text


def _write_private_text(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    if hasattr(os, "fchmod"):
        os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def cmd_docker_env(args):
    example = parse_env_file(args.example)
    try:
        section = section_text(read_plain_settings(args.settings_file), SECTION)
    except OSError as e:
        _fail([f"the settings file {args.settings_file} can't be read: {e.strerror}"])
    except SettingsFileError as e:
        _fail([str(e)])
    keys_dir = os.path.abspath(args.keys_dir)
    env, errors = docker_env_values(example, section, os.environ, keys_dir)
    for name in KEY_FILES:
        path = os.path.join(keys_dir, name)
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            errors.append(f"{path} was not written from OCI Vault ({KEY_FILES[name]}): name it in VAULT_FILES")
    if errors:
        _fail(errors)
    for name in KEY_FILES:  # keygen (docker-compose.yml) gives them to the backend's user
        path = os.path.join(keys_dir, name)
        with open(path, encoding="utf-8") as f:
            text = f.read()
        _write_private_text(path, pem_text(text))
    os.makedirs(os.path.join(keys_dir, "db"), exist_ok=True)  # docker-compose.yml mounts it (a CA, if any)
    _write_private_text(args.out, docker_env_text(env))
    print(f"settings ready: {len(env)} settings in {args.out}, {len(KEY_FILES)} key files in {keys_dir}")


def cmd_to_file(args):
    example = parse_env_file(args.example)
    if args.github_env:
        out = subprocess.run(
            ["gh", "variable", "list", "--env", args.github_env, "--json", "name,value"], stdout=subprocess.PIPE, check=True
        ).stdout
        source = {item["name"]: item["value"] for item in json.loads(out.decode("utf-8") or "[]")}
    else:
        source = parse_env_file(args.env_file).active
    known = set(example.all)
    lines = [
        f"# aegisrite-service's settings (not secret): the [{SECTION}] section of the environment's settings",
        "# file. Add the other repositories' sections, then `sudo aegis-settings-edit <env> --import <file>`",
        "# and delete the plain file. Passwords, tokens and keys stay in OCI Vault (aegis_env.py vault-names).",
        "",
        f"[{SECTION}]",
    ]
    written, vault = 0, []
    for key in example.all:
        if key in IGNORED or key not in source:
            continue
        if key in SECRET_KEYS:
            vault.append(key)
            continue
        value = str(source[key])
        if "\n" in value:
            _fail([f"{key} holds several lines, which a settings file can't"])
        lines.append(f"{key}={value}")
        written += 1
    unknown = sorted(k for k in source if k not in known and k not in (VAULT_OCID, VAULT_PREFIX, VAULT_REGION, VAULT_OPTIONAL, SETTINGS_FILE))
    fd = os.open(args.out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    print(f"{written} settings written to {args.out} (mode 600); encrypt it, then delete it")
    if vault:
        print("left out, they belong in OCI Vault: " + ", ".join(vault))
    if unknown:
        print("left out (not settings .env.example lists): " + ", ".join(unknown))


def cmd_settings_template(args):
    text = settings_template(args.example)
    with open(args.out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    keys = parse_env_text(text)
    print(f"{args.out}: {len(keys.active)} required and {len(keys.commented)} optional settings")


def cmd_vault_names(args):
    example = parse_env_file(args.example)
    for name in needed_in_vault(example, set(args.optional)):
        print(args.prefix + name)


def _gh(argv, value, dry_run):
    if dry_run:
        print("  would run: gh " + " ".join(argv))
        return
    proc = subprocess.run(["gh"] + argv, input=value.encode("utf-8"))
    if proc.returncode != 0:
        sys.exit("gh {} failed".format(" ".join(argv)))


def cmd_to_github(args):
    example = parse_env_file(args.example)
    local = parse_env_file(args.env_file)
    if args.repo:
        os.environ["GH_REPO"] = args.repo
    env = args.environment
    print(f"GitHub Environment {env}{' (dry run)' if args.dry_run else ''}")
    if not args.dry_run:
        # Creates the environment if it doesn't exist yet; leaves an existing one as it is.
        subprocess.run(["gh", "api", "--silent", "-X", "PUT", "repos/{owner}/{repo}/environments/" + env], check=True)

    known = set(example.all)
    skipped, unknown, empty, vault = [], [], [], []
    for key, value in local.active.items():
        if key in IGNORED:
            skipped.append(key)
            continue
        if key not in known:
            unknown.append(key)
            continue
        if key in SECRET_KEYS:
            vault.append(key)  # never uploaded: it belongs in OCI Vault
            continue
        if value == "":
            empty.append(key)
            continue
        print(f"variable {key}")
        _gh(["variable", "set", key, "--env", env], value, args.dry_run)

    if args.db_ca:
        with open(args.db_ca, encoding="utf-8") as f:
            print(f"secret   {DB_CA} (from {args.db_ca})")
            _gh(["secret", "set", DB_CA, "--env", env], f.read(), args.dry_run)

    if vault:
        print(
            "not uploaded, they belong in OCI Vault (as <OCI_SECRET_PREFIX><NAME>, see `vault-names`): "
            + ", ".join(f"{k} -> {vault_name(k)}" for k in vault)
        )
    if empty:
        print("left out (empty; passed to the cluster as empty): " + ", ".join(empty))
    if skipped:
        print("left out (not used on Kubernetes): " + ", ".join(skipped))
    if unknown:
        print("left out (not in .env.example): " + ", ".join(unknown))
    print(f"Also set the variables {VAULT_OCID} and, if used, {VAULT_PREFIX}, {VAULT_REGION}, {VAULT_OPTIONAL}.")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--example", default=EXAMPLE, help="the list of settings (default: .env.example)")
    sub = p.add_subparsers(dest="command")

    c = sub.add_parser("check", help=".env.example, this script's lists and the workflow agree")
    c.add_argument("--workflow", default=WORKFLOW, help="the workflow that deploys (default: ci-cd.yml)")
    c.add_argument("--sample", metavar="FILE", help="also write a values file from .env.example's own values")
    c.add_argument("--sample-file", metavar="FILE", help="also write a values file in the settings file's form")
    c.set_defaults(func=cmd_check)

    a = sub.add_parser("apply", help="in the cluster: decrypt the settings file and write the settings Secrets")
    a.add_argument("--encrypted", required=True, help="the armored age file (settings-apply.yaml mounts it)")
    a.set_defaults(func=cmd_apply)

    de = sub.add_parser("docker-env", help="on the server, from aegis-start.sh: write compose.env and finish the key files")
    de.add_argument("--settings-file", required=True, help="the plain settings file")
    de.add_argument("--out", required=True, help="the compose.env to write (mode 600)")
    de.add_argument("--keys-dir", required=True, help="where aegis-start.sh wrote the key files (VAULT_FILES)")
    de.set_defaults(func=cmd_docker_env)

    st = sub.add_parser("settings-template", help="write the settings file's template from .env.example")
    st.add_argument("--out", default=TEMPLATE, help="default: .github/deploy/settings-file.example.env")
    st.set_defaults(func=cmd_settings_template)

    t = sub.add_parser("to-file", help="write the settings that are not secret as a settings file to encrypt")
    src = t.add_mutually_exclusive_group(required=True)
    src.add_argument("--env-file", help="a local .env file")
    src.add_argument("--github-env", help="a GitHub Environment (dev or sit) whose variables to take (needs gh, signed in)")
    t.add_argument("--out", required=True, help="the plain settings file to write (mode 600)")
    t.set_defaults(func=cmd_to_file)

    r = sub.add_parser("render", help="GitHub variables to the chart's settings values (secrets stay in Vault)")
    r.add_argument("--environment", required=True, help="dev or sit, named in the error messages")
    r.add_argument("--out", required=True, help="where to write the values file (mode 600)")
    r.set_defaults(func=cmd_render)

    v = sub.add_parser("vault-names", help="the OCI Vault secrets an environment needs, by name")
    v.add_argument("--prefix", default="", help="the environment's OCI_SECRET_PREFIX, e.g. CDB-PDB-")
    v.add_argument("optional", nargs="*", help="secrets .env.example leaves empty that you set (VAULT_OPTIONAL_SECRETS)")
    v.set_defaults(func=cmd_vault_names)

    g = sub.add_parser("to-github", help="upload a local .env's variables to a GitHub Environment (needs gh, signed in)")
    g.add_argument("environment", help="dev or sit")
    g.add_argument("env_file", help="the .env file whose settings that are not secret to upload")
    g.add_argument("--repo", help="owner/name (default: this checkout's GitHub repository)")
    g.add_argument("--db-ca", help="the database's CA certificate, uploaded as POSTGRES_CA_PEM")
    g.add_argument("--dry-run", action="store_true", help="show what would be uploaded, upload nothing")
    g.set_defaults(func=cmd_to_github)

    args = p.parse_args()
    if not getattr(args, "func", None):
        p.print_help()
        sys.exit(2)
    args.func(args)


if __name__ == "__main__":
    main()
