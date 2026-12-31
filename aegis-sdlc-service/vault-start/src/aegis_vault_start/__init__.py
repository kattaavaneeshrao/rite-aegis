"""Read a container's secrets from OCI Vault when it starts, then run its command.

The image's ENTRYPOINT. Nothing is written to disk unless a file is asked for, and secret values are
never printed. Settings, all from the container's environment:

``VAULT_SECRETS``
    ``ENV_VAR=NAME`` pairs separated by spaces: each Vault secret is put in the command's environment.
``VAULT_FILES``
    ``/absolute/path=NAME`` pairs: each secret is written to that file, readable by its owner only.
    Meant for an in-memory volume, for programs that read a password file (PostgreSQL, Redis).
    With no command, the files are written and it stops (an init container).
``OCI_VAULT_OCID``
    The vault the secrets are in. Required when either list is set.
``OCI_SECRET_PREFIX``
    Put before every name, for the RITE convention ``<CDB>-<PDB>-<NAME>``. Optional.
``OCI_REGION``
    The vault's region. Optional: the server's own region by default.

It signs in as the server (instance principal), so no key or password is needed to reach Vault.
With neither list set it runs the command unchanged, so local Compose behaves as before.
Any failure stops the container with exit code 78 (fail closed) and a line naming the secret.
"""

from __future__ import annotations

import base64
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import NoReturn

EXIT_CONFIG = 78
"""sysexits' EX_CONFIG: a setting or secret is missing; restarting won't help until it is fixed."""
EXIT_NOT_FOUND = 127
"""The command to run doesn't exist, as a shell would report it."""

_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
# OCI secret names: letters, digits, hyphen, underscore and dot, at most 255 characters.
_SECRET_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,255}$")


class StartError(Exception):
    """A setting or a secret is wrong; the message never contains a secret value."""


Fetch = Callable[[str], str]
"""Reads one secret by its full Vault name and returns its text."""
Exec = Callable[[str, list[str], dict[str, str]], NoReturn]


@dataclass(frozen=True)
class Plan:
    env: dict[str, str]
    """Environment variable -> secret name (without the prefix)."""
    files: dict[str, str]
    """Absolute path -> secret name (without the prefix)."""

    @property
    def names(self) -> list[str]:
        """Each secret once, in the order first asked for."""
        return list(dict.fromkeys([*self.env.values(), *self.files.values()]))


def _pairs(setting: str, value: str, key_ok: Callable[[str], bool], key_kind: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in value.split():
        key, sep, name = item.partition("=")
        if not sep or not key or not name:
            raise StartError(f"{setting}: '{item}' is not {key_kind}=NAME")
        if not key_ok(key):
            raise StartError(f"{setting}: '{key}' is not a valid {key_kind}")
        if not _SECRET_NAME.match(name):
            raise StartError(f"{setting}: '{name}' is not a valid secret name")
        if key in out:
            raise StartError(f"{setting}: '{key}' is given twice")
        out[key] = name
    return out


def plan_from(environ: Mapping[str, str]) -> Plan:
    """Read VAULT_SECRETS and VAULT_FILES."""
    env = _pairs(
        "VAULT_SECRETS", environ.get("VAULT_SECRETS", ""), lambda k: bool(_ENV_NAME.match(k)), "ENV_VAR"
    )
    files = _pairs(
        "VAULT_FILES",
        environ.get("VAULT_FILES", ""),
        lambda k: os.path.isabs(k) and not k.endswith("/"),
        "/absolute/path",
    )
    return Plan(env=env, files=files)


def _text(name: str, raw: str) -> str:
    """The secret as text: trailing line breaks dropped, as ``$(...)`` in a shell would."""
    text = raw.rstrip("\r\n")
    if not text:
        raise StartError(f"{name}: the secret is empty")
    if "\x00" in text:
        raise StartError(f"{name}: the secret contains a NUL character")
    return text


def oci_fetcher(vault_id: str, region: str | None) -> Fetch:
    """Read secrets from one vault, signed in as this server (instance principal)."""
    import oci

    signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner()
    client = oci.secrets.SecretsClient({"region": region or signer.region}, signer=signer)

    def fetch(full_name: str) -> str:
        bundle = client.get_secret_bundle_by_name(secret_name=full_name, vault_id=vault_id, stage="CURRENT")
        content = bundle.data.secret_bundle_content
        if getattr(content, "content_type", "BASE64") != "BASE64":
            raise StartError(f"{full_name}: unexpected content type")
        return base64.b64decode(content.content or "", validate=True).decode("utf-8")

    return fetch


def _reason(exc: BaseException) -> str:
    """Why a read failed, without anything that could hold the value."""
    if isinstance(exc, StartError):
        return str(exc)
    status, code = getattr(exc, "status", None), getattr(exc, "code", None)
    if status is not None or code is not None:  # oci.exceptions.ServiceError
        return f"Vault said {status} {code}"
    return type(exc).__name__


def _write(path: str, text: str) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        if hasattr(os, "fchmod"):  # a file that was already there keeps no wider mode
            os.fchmod(fd, 0o600)
        os.write(fd, text.encode("utf-8"))
    finally:
        os.close(fd)


def main(
    argv: Sequence[str],
    environ: Mapping[str, str],
    make_fetch: Callable[[str, str | None], Fetch] = oci_fetcher,
    execvpe: Exec = os.execvpe,
) -> int:
    """Read the secrets, then exec ``argv``. Returns an exit code only when it doesn't exec."""
    command = list(argv)
    try:
        plan = plan_from(environ)
        if not plan.env and not plan.files:
            if not command:
                raise StartError("nothing to do: no command and no VAULT_SECRETS or VAULT_FILES")
            return _exec(command, dict(environ), execvpe)
        if plan.env and not command:
            raise StartError("VAULT_SECRETS needs a command to pass the secrets to")
        vault_id = environ.get("OCI_VAULT_OCID", "").strip()
        if not vault_id:
            raise StartError("OCI_VAULT_OCID is not set")
        prefix = environ.get("OCI_SECRET_PREFIX", "").strip()
        if prefix and not _SECRET_NAME.match(prefix):
            raise StartError("OCI_SECRET_PREFIX is not a valid secret name prefix")
        region = environ.get("OCI_REGION", "").strip() or None

        try:
            fetch = make_fetch(vault_id, region)
        except Exception as exc:
            raise StartError(f"cannot sign in to Vault as this server: {_reason(exc)}") from None

        values: dict[str, str] = {}
        for name in plan.names:
            full = prefix + name
            try:
                values[name] = _text(full, fetch(full))
            except StartError:
                raise
            except Exception as exc:
                raise StartError(f"{full}: {_reason(exc)}") from None

        for path, name in plan.files.items():
            try:
                _write(path, values[name])
            except OSError as exc:
                raise StartError(f"{path}: cannot write the file ({exc.strerror})") from None

        if not command:
            return 0
        child = dict(environ)
        child.update({var: values[name] for var, name in plan.env.items()})
        return _exec(command, child, execvpe)
    except StartError as exc:
        print(f"vault-start: {exc}", file=sys.stderr, flush=True)
        return EXIT_CONFIG


def _exec(command: list[str], env: dict[str, str], execvpe: Exec) -> int:
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        execvpe(command[0], command, env)
    except OSError as exc:
        print(f"vault-start: {command[0]}: {exc.strerror}", file=sys.stderr, flush=True)
        return EXIT_NOT_FOUND


def run() -> NoReturn:
    """Console entry point: ``aegis-vault-start [command ...]``."""
    sys.exit(main(sys.argv[1:], os.environ))


__all__ = ["EXIT_CONFIG", "Plan", "StartError", "main", "oci_fetcher", "plan_from", "run"]
