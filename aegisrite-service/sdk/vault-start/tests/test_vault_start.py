"""aegis-vault-start: reads the asked-for secrets, fails closed, never prints a value."""

from __future__ import annotations

import base64
import os
import stat
import sys
from collections.abc import Mapping, Sequence
from types import SimpleNamespace
from typing import NoReturn

import pytest

import aegis_vault_start as vs

VAULT = "ocid1.vault.oc1.ap-hyderabad-1.example"


class Exec(Exception):
    """Raised by the fake exec, so a test can see what would have run."""

    def __init__(self, file: str, args: Sequence[str], env: Mapping[str, str]) -> None:
        super().__init__(file)
        self.file, self.argv, self.env = file, list(args), dict(env)


def fake_exec(file: str, args: Sequence[str], env: Mapping[str, str]) -> NoReturn:
    raise Exec(file, args, env)


def vault(
    secrets: dict[str, str], calls: list[str] | None = None, seen: list[tuple[str, str | None]] | None = None
):
    def make(vault_id: str, region: str | None) -> vs.Fetch:
        if seen is not None:
            seen.append((vault_id, region))

        def fetch(name: str) -> str:
            if calls is not None:
                calls.append(name)
            if name not in secrets:
                raise LookupError(name)
            return secrets[name]

        return fetch

    return make


def run(argv: list[str], environ: dict[str, str], make=None) -> int | Exec:
    """The exit code, or the Exec that would have replaced the process."""
    try:
        return vs.main(argv, environ, make_fetch=make or vault({}), execvpe=fake_exec)
    except Exec as e:
        return e


def test_without_vault_settings_the_command_runs_unchanged() -> None:
    def must_not_sign_in(vault_id: str, region: str | None) -> vs.Fetch:
        raise AssertionError("Vault was contacted")

    out = run(["uvicorn", "app.main:app"], {"PATH": "/bin", "A": "1"}, make=must_not_sign_in)
    assert isinstance(out, Exec)
    assert out.argv == ["uvicorn", "app.main:app"]
    assert out.env == {"PATH": "/bin", "A": "1"}


def test_secrets_go_into_the_command_environment_with_the_prefix(capsys: pytest.CaptureFixture[str]) -> None:
    calls: list[str] = []
    seen: list[tuple[str, str | None]] = []
    environ = {
        "VAULT_SECRETS": "DATABASE_PASSWORD=AEGIS-DB-PASSWORD  JWT_SECRET=AEGIS-JWT\tREADONLY_PW=AEGIS-DB-PASSWORD",
        "OCI_VAULT_OCID": VAULT,
        "OCI_SECRET_PREFIX": "CDB1-PDB1-",
        "OCI_REGION": "ap-hyderabad-1",
        "DATABASE_PASSWORD": "from-env-file",
    }
    make = vault({"CDB1-PDB1-AEGIS-DB-PASSWORD": "s3cret\n", "CDB1-PDB1-AEGIS-JWT": "jwt-value"}, calls, seen)
    out = run(["sh", "-c", "exec app"], environ, make)

    assert isinstance(out, Exec)
    assert out.argv == ["sh", "-c", "exec app"]
    assert out.env["DATABASE_PASSWORD"] == "s3cret"  # Vault wins; trailing line break dropped
    assert out.env["JWT_SECRET"] == "jwt-value"
    assert out.env["READONLY_PW"] == "s3cret"
    # each secret read once
    assert calls == ["CDB1-PDB1-" + name for name in ("AEGIS-DB-PASSWORD", "AEGIS-JWT")]
    assert seen == [(VAULT, "ap-hyderabad-1")]
    assert "s3cret" not in capsys.readouterr().err


def test_region_defaults_to_the_servers_own() -> None:
    seen: list[tuple[str, str | None]] = []
    environ = {"VAULT_SECRETS": "A=X", "OCI_VAULT_OCID": VAULT}
    run(["true"], environ, vault({"X": "v"}, seen=seen))
    assert seen == [(VAULT, None)]


def test_files_are_written_owner_only_and_with_no_command_it_stops(tmp_path) -> None:
    target = tmp_path / "redis-password"
    target.write_text("old, longer value")
    environ = {"VAULT_FILES": f"{target}=REDIS-PASSWORD", "OCI_VAULT_OCID": VAULT}
    out = run([], environ, vault({"REDIS-PASSWORD": "r3dis\r\n"}))

    assert out == 0
    assert target.read_text() == "r3dis"
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(target).st_mode) == 0o600


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"VAULT_SECRETS": "A=X"}, "OCI_VAULT_OCID is not set"),
        ({"VAULT_SECRETS": "A", "OCI_VAULT_OCID": VAULT}, "'A' is not ENV_VAR=NAME"),
        ({"VAULT_SECRETS": "1A=X", "OCI_VAULT_OCID": VAULT}, "'1A' is not a valid ENV_VAR"),
        ({"VAULT_SECRETS": "A=X;rm", "OCI_VAULT_OCID": VAULT}, "'X;rm' is not a valid secret name"),
        ({"VAULT_SECRETS": "A=X A=Y", "OCI_VAULT_OCID": VAULT}, "'A' is given twice"),
        ({"VAULT_FILES": "relative/path=X", "OCI_VAULT_OCID": VAULT}, "not a valid /absolute/path"),
        (
            {"VAULT_SECRETS": "A=X", "OCI_VAULT_OCID": VAULT, "OCI_SECRET_PREFIX": "bad prefix/"},
            "OCI_SECRET_PREFIX",
        ),
    ],
)
def test_bad_settings_fail_closed(
    environ: dict[str, str], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    out = run(["app"], environ, vault({"X": "v", "Y": "v"}))
    assert out == vs.EXIT_CONFIG
    assert message in capsys.readouterr().err


def test_no_command_and_nothing_to_do_fails() -> None:
    out = run([], {})
    assert out == vs.EXIT_CONFIG


def test_env_secrets_need_a_command(capsys: pytest.CaptureFixture[str]) -> None:
    out = run([], {"VAULT_SECRETS": "A=X", "OCI_VAULT_OCID": VAULT}, vault({"X": "v"}))
    assert out == vs.EXIT_CONFIG
    assert "needs a command" in capsys.readouterr().err


@pytest.mark.parametrize(("value", "why"), [("", "empty"), ("\n", "empty"), ("a\x00b", "NUL")])
def test_an_empty_or_odd_secret_stops_the_start(
    value: str, why: str, capsys: pytest.CaptureFixture[str]
) -> None:
    out = run(["app"], {"VAULT_SECRETS": "A=X", "OCI_VAULT_OCID": VAULT}, vault({"X": value}))
    err = capsys.readouterr().err
    assert out == vs.EXIT_CONFIG
    assert "X: the secret" in err
    assert why in err


def test_a_missing_secret_names_it_but_never_prints_values(capsys: pytest.CaptureFixture[str]) -> None:
    environ = {"VAULT_SECRETS": "A=GOOD B=MISSING", "OCI_VAULT_OCID": VAULT, "OCI_SECRET_PREFIX": "C-P-"}
    out = run(["app"], environ, vault({"C-P-GOOD": "top-secret-value"}))
    err = capsys.readouterr().err
    assert out == vs.EXIT_CONFIG
    assert "C-P-MISSING: LookupError" in err
    assert "top-secret-value" not in err


def test_a_vault_refusal_reports_status_and_code_only(capsys: pytest.CaptureFixture[str]) -> None:
    class ServiceError(Exception):
        status, code = 404, "NotAuthorizedOrNotFound"

    def make(vault_id: str, region: str | None) -> vs.Fetch:
        def fetch(name: str) -> str:
            raise ServiceError("long message with request details")

        return fetch

    out = run(["app"], {"VAULT_SECRETS": "A=X", "OCI_VAULT_OCID": VAULT}, make)
    err = capsys.readouterr().err
    assert out == vs.EXIT_CONFIG
    assert "X: Vault said 404 NotAuthorizedOrNotFound" in err
    assert "request details" not in err


def test_cannot_sign_in(capsys: pytest.CaptureFixture[str]) -> None:
    def make(vault_id: str, region: str | None) -> vs.Fetch:
        raise ConnectionError("metadata service unreachable")

    out = run(["app"], {"VAULT_SECRETS": "A=X", "OCI_VAULT_OCID": VAULT}, make)
    assert out == vs.EXIT_CONFIG
    assert "cannot sign in to Vault as this server: ConnectionError" in capsys.readouterr().err


def test_a_file_that_cannot_be_written_fails_closed(tmp_path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "missing-dir" / "pw"
    out = run([], {"VAULT_FILES": f"{path}=X", "OCI_VAULT_OCID": VAULT}, vault({"X": "v"}))
    assert out == vs.EXIT_CONFIG
    assert "cannot write the file" in capsys.readouterr().err


def test_an_unknown_command_exits_127(capsys: pytest.CaptureFixture[str]) -> None:
    def missing(file: str, args: Sequence[str], env: Mapping[str, str]) -> NoReturn:
        raise FileNotFoundError(2, "No such file or directory")

    assert vs.main(["no-such-app"], {}, execvpe=missing) == 127
    assert "no-such-app: No such file or directory" in capsys.readouterr().err


def test_oci_fetcher_decodes_the_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []

    class Signer:
        region = "ap-hyderabad-1"

    class Client:
        def __init__(self, config: dict[str, str], signer: object) -> None:
            calls.append({"config": config})

        def get_secret_bundle_by_name(self, **kw: str) -> SimpleNamespace:
            calls.append(kw)
            content = SimpleNamespace(content_type="BASE64", content=base64.b64encode(b"p@ss\n").decode())
            return SimpleNamespace(data=SimpleNamespace(secret_bundle_content=content))

    fake = SimpleNamespace(
        auth=SimpleNamespace(signers=SimpleNamespace(InstancePrincipalsSecurityTokenSigner=Signer)),
        secrets=SimpleNamespace(SecretsClient=Client),
    )
    monkeypatch.setitem(sys.modules, "oci", fake)

    fetch = vs.oci_fetcher(VAULT, None)
    assert fetch("C-P-X") == "p@ss\n"
    assert calls == [
        {"config": {"region": "ap-hyderabad-1"}},
        {"secret_name": "C-P-X", "vault_id": VAULT, "stage": "CURRENT"},
    ]
