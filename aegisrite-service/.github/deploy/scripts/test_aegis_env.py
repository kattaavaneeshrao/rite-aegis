"""Tests of aegis_env.py's settings file (render's file mode, apply). Standard library unittest:

    python3 -m unittest discover -s .github/deploy/scripts -p "test_aegis_env.py"

The decrypting tests need pyrage (the backend image has it) and are skipped without it.
"""

import base64
import json
import os
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import aegis_env as ae  # noqa: E402

try:
    import pyrage
except ImportError:  # the runner's python3
    pyrage = None

EXAMPLE = ae.parse_env_file(ae.EXAMPLE)
VAULT_VARS = {ae.VAULT_OCID: "ocid1.vault.oc1.test", ae.VAULT_PREFIX: "CDB-PDB-"}


def settings_text(**overrides):
    """A plain settings file with .env.example's own values in [aegisrite-service], beside another
    repository's section that holds clashing names (which aegisrite-service must not read)."""
    values = {k: v for k, v in EXAMPLE.active.items() if k not in ae.IGNORED and k not in ae.SECRET_KEYS and v != ""}
    values.update(overrides)
    other = "[aegis-sdlc-service]\nSDLC_DB_HOST=sdlc-db\nLOG_LEVEL=WARNING\nNOT_AN_AEGIS_SETTING=1\n"
    return other + "\n[aegisrite-service]\n" + "".join(f"{k}={v}\n" for k, v in values.items()) + "\n[aegisrite-web]\n"


def armor(data):
    body = base64.b64encode(data).decode("ascii")
    return "\n".join([ae.AGE_BEGIN] + [body[i : i + 64] for i in range(0, len(body), 64)] + [ae.AGE_END]) + "\n"


class FakeSecrets:
    def __init__(self, fail=None):
        self.written, self.fail = {}, fail

    def put(self, name, data):
        if self.fail:
            raise ae.SettingsFileError(self.fail)
        self.written[name] = dict(data)


class RenderFileMode(unittest.TestCase):
    def sample(self):
        return armor(ae.AGE_MAGIC + b"-> X25519 sample\nsample\n")

    def test_values_hold_only_the_ciphertext_and_vault_names(self):
        encrypted = self.sample()
        values, errors = ae.build_file(EXAMPLE, VAULT_VARS, {}, encrypted)
        self.assertEqual(errors, [])
        s = values["settings"]
        self.assertEqual(sorted(s), ["dbCa", "encrypted", "mode", "vault"])
        self.assertEqual((s["mode"], s["encrypted"]), ("file", encrypted))
        self.assertEqual(s["vault"]["ageKey"], ae.AGE_KEY)
        self.assertIn(ae.AGE_KEY, s["vault"]["names"])
        self.assertNotIn("kbMigrate", s["vault"])  # depends on the settings: apply works it out

    def test_vault_names_match_the_github_variables_mode(self):
        file_vault = ae.build_file(EXAMPLE, VAULT_VARS, {}, self.sample())[0]["settings"]["vault"]
        vars_ = {k: v for k, v in EXAMPLE.active.items() if k not in ae.SECRET_KEYS and v != ""}
        vars_.update(VAULT_VARS)
        vars_vault = ae.build(EXAMPLE, vars_, {})[0]["settings"]["vault"]
        for key in ("backend", "kb", "keyFiles", "redisPassword", "coreDbPassword", "ocid", "prefix", "region"):
            self.assertEqual(file_vault[key], vars_vault[key], key)

    def test_a_setting_kept_as_a_github_variable_is_refused(self):
        _, errors = ae.build_file(EXAMPLE, dict(VAULT_VARS, LOG_LEVEL="info"), {}, self.sample())
        self.assertTrue(any("LOG_LEVEL is a setting" in e for e in errors), errors)

    def test_a_password_as_a_github_variable_is_refused(self):
        _, errors = ae.build_file(EXAMPLE, dict(VAULT_VARS, POSTGRES_PASSWORD="x"), {}, self.sample())
        self.assertTrue(any("POSTGRES_PASSWORD is a password" in e for e in errors), errors)

    def test_a_file_that_is_not_armored_age_is_refused(self):
        for text, why in [
            ("", "empty"),
            ("LOG_LEVEL=info\n", "not an armored age file"),
            (f"{ae.AGE_BEGIN}\n!!!!\n{ae.AGE_END}\n", "not base64"),
            (armor(b"plain text, not age"), "not age-encrypted"),
        ]:
            _, errors = ae.build_file(EXAMPLE, VAULT_VARS, {}, text)
            self.assertTrue(any(why in e for e in errors), (why, errors))

    def test_missing_vault_ocid(self):
        _, errors = ae.build_file(EXAMPLE, {}, {}, self.sample())
        self.assertTrue(any(ae.VAULT_OCID in e for e in errors), errors)


class ServerVault(unittest.TestCase):
    """With the settings file, where the vault is may come from the server's settings.conf."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.settings = os.path.join(self.dir, "dev.env")
        self.conf = os.path.join(self.dir, ae.SERVER_CONF)

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def write_conf(self, text):
        with open(self.conf, "w", encoding="utf-8", newline="") as f:
            f.write(text)

    def test_the_vault_comes_from_settings_conf(self):
        self.write_conf("OCI_VAULT_OCID=ocid1.vault.oc1.conf\nOCI_SECRET_PREFIX=AEGNP-AEGDEV-\nOCI_REGION=us-ashburn-1\n")
        vars_, errors = ae.with_server_vault({ae.SETTINGS_FILE: self.settings}, self.settings)
        self.assertEqual(errors, [])
        values, build_errors = ae.build_file(EXAMPLE, vars_, {}, RenderFileMode().sample())
        self.assertEqual(build_errors, [])
        vault = values["settings"]["vault"]
        self.assertEqual((vault["ocid"], vault["prefix"], vault["region"]), ("ocid1.vault.oc1.conf", "AEGNP-AEGDEV-", "us-ashburn-1"))

    def test_comments_quotes_and_windows_line_ends_are_read(self):
        self.write_conf('# where dev\'s vault is\r\nOCI_VAULT_OCID="ocid1.vault.oc1.q"\r\n\r\nSOMETHING_ELSE=1\r\n')
        conf, errors = ae.server_vault(self.settings)
        self.assertEqual((conf, errors), ({ae.VAULT_OCID: "ocid1.vault.oc1.q"}, []))

    def test_the_same_value_in_github_too_is_refused(self):
        self.write_conf("OCI_VAULT_OCID=ocid1.vault.oc1.conf\n")
        _, errors = ae.with_server_vault({ae.VAULT_OCID: "ocid1.vault.oc1.github"}, self.settings)
        self.assertTrue(any("OCI_VAULT_OCID is set on this server" in e for e in errors), errors)

    def test_without_settings_conf_the_github_variables_still_say_where(self):
        vars_, errors = ae.with_server_vault(dict(VAULT_VARS), self.settings)
        self.assertEqual((vars_, errors), (VAULT_VARS, []))

    def test_neither_names_the_missing_ocid_and_both_places(self):
        vars_, _ = ae.with_server_vault({}, self.settings)
        _, errors = ae.build_file(EXAMPLE, vars_, {}, RenderFileMode().sample())
        self.assertTrue(any(ae.VAULT_OCID in e and ae.SERVER_CONF in e for e in errors), errors)

    @unittest.skipIf(os.name != "posix" or os.geteuid() == 0, "needs a POSIX user that file modes apply to")
    def test_an_unreadable_settings_conf_says_how_to_fix_it(self):
        self.write_conf("OCI_VAULT_OCID=ocid1.vault.oc1.conf\n")
        os.chmod(self.conf, 0)
        conf, errors = ae.server_vault(self.settings)
        self.assertEqual(conf, {})
        self.assertTrue(any("mode 640" in e for e in errors), errors)


@unittest.skipIf(pyrage is None, "pyrage is not installed")
class Apply(unittest.TestCase):
    def setUp(self):
        self.identity = pyrage.x25519.Identity.generate()
        self.key_text = f"# created: today\n# public key: {self.identity.to_public()}\n{self.identity}\n"
        self.env = dict(VAULT_VARS)

    def encrypt(self, text, recipient=None):
        recipient = recipient or self.identity.to_public()
        return armor(pyrage.encrypt(text.encode("utf-8"), [recipient]))

    def test_writes_the_three_secrets(self):
        writer = FakeSecrets()
        count, errors = ae.apply_settings(EXAMPLE, self.encrypt(settings_text(LOG_LEVEL="debug")), self.key_text, self.env, writer)
        self.assertEqual(errors, [])
        self.assertEqual(sorted(writer.written), sorted(ae.SETTINGS_SECRETS))
        self.assertEqual(writer.written["aegis-config"]["LOG_LEVEL"], "debug")
        self.assertEqual(count, len(writer.written["aegis-config"]))
        self.assertIn(ae.KB_MIGRATE_KEY, writer.written["aegis-kb-env"])
        self.assertIn("PGPASSWORD=", writer.written["aegis-kb-env"][ae.KB_MIGRATE_KEY])

    def test_same_settings_as_the_github_variables_mode(self):
        writer = FakeSecrets()
        ae.apply_settings(EXAMPLE, self.encrypt(settings_text()), self.key_text, self.env, writer)
        vars_ = {k: v for k, v in EXAMPLE.active.items() if k not in ae.SECRET_KEYS and v != ""}
        vars_.update(VAULT_VARS)
        s = ae.build(EXAMPLE, vars_, {})[0]["settings"]
        self.assertEqual(writer.written["aegis-config"], s["config"])
        self.assertEqual(writer.written["aegis-core-env"], s["coreEnv"])
        kb = dict(writer.written["aegis-kb-env"])
        self.assertEqual(kb.pop(ae.KB_MIGRATE_KEY), s["vault"]["kbMigrate"])
        self.assertEqual(kb, s["kbEnv"])

    def test_reads_only_its_own_section(self):
        writer = FakeSecrets()
        _, errors = ae.apply_settings(EXAMPLE, self.encrypt(settings_text(LOG_LEVEL="DEBUG")), self.key_text, self.env, writer)
        self.assertEqual(errors, [])  # the other section's names are neither refused nor read
        self.assertEqual(writer.written["aegis-config"]["LOG_LEVEL"], "DEBUG")

    def test_no_section_of_its_own(self):
        text = "[aegis-sdlc-service]\nSDLC_DB_HOST=x\n"
        _, errors = ae.apply_settings(EXAMPLE, self.encrypt(text), self.key_text, self.env, FakeSecrets())
        self.assertEqual(errors, ["the settings file has no [aegisrite-service] section"])

    def test_a_setting_before_any_section(self):
        _, errors = ae.apply_settings(EXAMPLE, self.encrypt("LOG_LEVEL=INFO\n" + settings_text()), self.key_text, self.env, FakeSecrets())
        self.assertTrue(any("before any [section]" in e for e in errors), errors)

    def test_a_setting_twice_is_refused_and_nothing_written(self):
        # a corrected line added at the top of the section must not lose, unseen, to the old one below
        text = settings_text().replace("[aegisrite-service]\n", "[aegisrite-service]\nLOG_LEVEL=do-not-print-this-value\n")
        writer = FakeSecrets()
        _, errors = ae.apply_settings(EXAMPLE, self.encrypt(text), self.key_text, self.env, writer)
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("[aegisrite-service] sets a setting twice", errors[0])
        self.assertRegex(errors[0], r"line \d+: LOG_LEVEL \(first set on line \d+\)")
        self.assertNotIn("do-not-print-this-value", errors[0])
        self.assertEqual(writer.written, {})

    def test_a_setting_twice_across_a_repeated_section_is_refused(self):
        text = settings_text() + "[aegisrite-service]\nLOG_LEVEL=DEBUG\n"
        _, errors = ae.apply_settings(EXAMPLE, self.encrypt(text), self.key_text, self.env, FakeSecrets())
        self.assertTrue(any("LOG_LEVEL (first set on line" in e for e in errors), errors)

    def test_a_repeated_section_without_repeats_is_read_whole(self):
        text = settings_text()
        text = text.replace("\nLOG_LEVEL=INFO\n", "\n") + "[aegisrite-service]\nLOG_LEVEL=DEBUG\n"
        writer = FakeSecrets()
        _, errors = ae.apply_settings(EXAMPLE, self.encrypt(text), self.key_text, self.env, writer)
        self.assertEqual(errors, [])
        self.assertEqual(writer.written["aegis-config"]["LOG_LEVEL"], "DEBUG")

    def test_a_commented_out_line_is_not_a_repeat(self):
        text = settings_text().replace("[aegisrite-service]\n", "[aegisrite-service]\n# LOG_LEVEL=DEBUG\n")
        _, errors = ae.apply_settings(EXAMPLE, self.encrypt(text), self.key_text, self.env, FakeSecrets())
        self.assertEqual(errors, [])

    def test_wrong_key_writes_nothing(self):
        other = pyrage.x25519.Identity.generate()
        writer = FakeSecrets()
        _, errors = ae.apply_settings(EXAMPLE, self.encrypt(settings_text(), other.to_public()), self.key_text, self.env, writer)
        self.assertTrue(any("can't be opened" in e for e in errors), errors)
        self.assertEqual(writer.written, {})

    def test_not_an_age_key(self):
        _, errors = ae.apply_settings(EXAMPLE, self.encrypt(settings_text()), "hunter2", self.env, FakeSecrets())
        self.assertTrue(any("not an age key" in e for e in errors), errors)

    def test_missing_setting_typo_and_password_are_named_and_nothing_written(self):
        text = settings_text(POSTGRES_PASSWORD="x", LOG_LEVLE="info")
        text = "\n".join(line for line in text.splitlines() if not line.startswith("POSTGRES_HOST=")) + "\n"
        writer = FakeSecrets()
        _, errors = ae.apply_settings(EXAMPLE, self.encrypt(text), self.key_text, self.env, writer)
        joined = " | ".join(errors)
        self.assertIn("POSTGRES_HOST", joined)
        self.assertIn("LOG_LEVLE is not a setting", joined)
        self.assertIn("POSTGRES_PASSWORD is a password", joined)
        self.assertEqual(writer.written, {})

    def test_errors_never_show_a_value(self):
        secret_looking = "do-not-print-this-value"
        _, errors = ae.apply_settings(
            EXAMPLE, self.encrypt(settings_text(LOG_LEVLE=secret_looking)), self.key_text, self.env, FakeSecrets()
        )
        self.assertTrue(errors)
        self.assertNotIn(secret_looking, " ".join(errors))

    def test_kubernetes_refusal_is_reported(self):
        _, errors = ae.apply_settings(
            EXAMPLE, self.encrypt(settings_text()), self.key_text, self.env, FakeSecrets(fail="Secret aegis-config: 403")
        )
        self.assertEqual(errors, ["Secret aegis-config: 403"])


class DockerDeploy(unittest.TestCase):
    """docker-env (docker/server/aegis-start.sh): a plain settings file, the secrets rite-secret read."""

    SECRETS_DIR = "/run/user/1001/aegis/secrets"
    CONFIG = {
        "AEGIS_SERVER_IMAGE": "ghcr.io/o/aegisrite-service",
        "AEGIS_SERVER_TAG": "abc123",
        "AEGIS_SERVER_WEB_IMAGE": "ghcr.io/o/aegisrite-web",
        "AEGIS_SERVER_WEB_TAG": "dev",
        "FRONTEND_PORT": "17100",
    }

    def section(self, **overrides):
        overrides.setdefault("KB_VECTOR_BACKEND", "pgvector")
        return ae.section_text(settings_text(**overrides), ae.SECTION)

    def environ(self, **overrides):
        env = dict(self.CONFIG)
        for i, key in enumerate(sorted(ae._secrets_in_vault(EXAMPLE, set()))):
            env[key] = f"s3cr$t#{i}"
        env.update(overrides)
        return env

    def values(self, section=None, **environ):
        return ae.docker_env_values(EXAMPLE, section or self.section(), self.environ(**environ), self.SECRETS_DIR)

    def test_env_holds_the_settings_the_secrets_the_port_the_images_and_the_keys(self):
        env, errors = ae.docker_env_values(EXAMPLE, self.section(LOG_LEVEL="WARNING"), self.environ(), self.SECRETS_DIR)
        self.assertEqual(errors, [])
        self.assertEqual(env["LOG_LEVEL"], "WARNING")
        self.assertEqual(env["POSTGRES_PASSWORD"], self.environ()["POSTGRES_PASSWORD"])
        self.assertEqual(env["FRONTEND_PORT"], "17100")
        self.assertEqual(env["BACKEND_PORT"], EXAMPLE.active["BACKEND_PORT"])  # not published on the server
        self.assertEqual(env["COMPOSE_PROFILES"], "")
        self.assertEqual(env["AEGIS_SERVER_TAG"], "abc123")
        self.assertEqual(env[ae.DOCKER_SECRETS_DIR], self.SECRETS_DIR)
        self.assertNotIn(ae.VAULT_OCID, env)
        self.assertNotIn(ae.AGE_KEY_ENV, env)
        self.assertNotIn("NOT_AN_AEGIS_SETTING", env)  # another repository's section

    def test_an_optional_secret_is_passed_when_vault_secrets_names_it(self):
        env, errors = self.values(ENTRA_CLIENT_SECRET="entra")
        self.assertEqual(errors, [])
        self.assertEqual(env["ENTRA_CLIENT_SECRET"], "entra")

    def test_the_port_must_be_in_the_register_range(self):
        for port in ("5173", "18000", "", "17x00"):
            env, errors = self.values(FRONTEND_PORT=port)
            self.assertIsNone(env)
            self.assertTrue(any(e.startswith("set FRONTEND_PORT") for e in errors), port)

    def test_kb_migrations_by_kbs_own_login_use_its_password(self):
        env, errors = self.values(self.section(KB_DB_USER="kb_login", KB_MIGRATION_DB_USER="kb_login"))
        self.assertEqual(errors, [])
        self.assertEqual(env["KB_MIGRATION_DB_PASSWORD"], env["KB_DB_PASSWORD"])

    def test_a_secret_vault_did_not_give_is_named_without_values(self):
        env, errors = self.values(POSTGRES_PASSWORD="")
        self.assertIsNone(env)
        self.assertTrue(any("POSTGRES_PASSWORD" in e and "VAULT_SECRETS" in e for e in errors))
        self.assertFalse(any("s3cr" in e for e in errors))

    def test_a_quote_in_a_value_is_refused_without_showing_it(self):
        env, errors = self.values(SESSION_SECRET="it's-secret")
        self.assertIsNone(env)
        self.assertTrue(any(e.startswith("SESSION_SECRET's value has a quote") for e in errors))
        self.assertFalse(any("it's-secret" in e for e in errors))

    def test_qdrant_and_a_missing_image_are_refused(self):
        _, errors = self.values(self.section(KB_VECTOR_BACKEND="qdrant"), AEGIS_SERVER_TAG="")
        self.assertTrue(any("qdrant" in e for e in errors))
        self.assertTrue(any("AEGIS_SERVER_TAG" in e for e in errors))

    def test_the_plain_settings_file_is_read(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "dev.env")
            with open(path, "w", encoding="utf-8") as f:
                f.write(settings_text(KB_VECTOR_BACKEND="pgvector"))
            section = ae.section_text(ae.read_plain_settings(path), ae.SECTION)
        _, errors = self.values(section)
        self.assertEqual(errors, [])

    def test_an_encrypted_settings_file_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "dev.env")
            with open(path, "w", encoding="utf-8") as f:
                f.write(armor(ae.AGE_MAGIC + b"x"))
            with self.assertRaises(ae.SettingsFileError) as cm:
                ae.read_plain_settings(path)
        self.assertIn("encrypted", str(cm.exception))

    def test_a_password_in_the_plain_file_is_refused(self):
        _, errors = self.values(self.section(POSTGRES_PASSWORD="nope"))
        self.assertTrue(any(e.startswith("POSTGRES_PASSWORD is a password or token") for e in errors))
        self.assertFalse(any("nope" in e for e in errors))

    def test_text_is_single_quoted(self):
        self.assertIn("A='x$y #z'\n", ae.docker_env_text({"A": "x$y #z"}))

    def test_a_pem_key_on_one_line_gets_its_line_breaks_back(self):
        body = base64.b64encode(bytes(range(48)) * 2).decode()  # 128 characters: two full lines
        pem = f"-----BEGIN PRIVATE KEY-----\n{body[:64]}\n{body[64:]}\n-----END PRIVATE KEY-----\n"
        flat = pem.replace("\n", "")
        self.assertEqual(ae.pem_text(flat), pem)
        self.assertEqual(ae.pem_text(pem), pem)
        self.assertEqual(ae.pem_text("fernet-key=\n"), "fernet-key=\n")  # not PEM: unchanged

    def test_every_variable_compose_requires_is_written(self):
        env, errors = self.values()
        self.assertEqual(errors, [])
        required = set()
        for name in ("docker-compose.yml", "docker-compose.server.yml"):
            with open(os.path.join(ae.ROOT, "docker", name), encoding="utf-8") as f:
                required |= set(re.findall(r"\$\{([A-Z_][A-Z0-9_]*):?\?", f.read()))
        # the SDLC service's secrets: its profile is never on in this deploy
        required -= {"SDLC_DB_PASSWORD", "SDLC_SANDBOX_TOKEN"}
        self.assertEqual(sorted(required - set(env)), [])

    def test_the_config_template_names_every_secret_and_key_file(self):
        with open(os.path.join(ae.ROOT, "docker", "server", "aegis.env.example"), encoding="utf-8") as f:
            conf = dict(re.findall(r'^([A-Z_]+)="?(.*?)"?$', f.read(), re.M))
        secrets = dict(p.split("=", 1) for p in conf["VAULT_SECRETS"].split())
        self.assertEqual(sorted(set(ae._secrets_in_vault(EXAMPLE, set())) - set(secrets)), [])
        self.assertTrue(set(secrets) <= ae.SECRET_KEYS)
        files = dict(p.split("=", 1) for p in conf["VAULT_FILES"].split())
        self.assertEqual(files, ae.KEY_FILES)
        # Left empty in the example (each server takes its own port from its register); when set, a valid one.
        if conf["FRONTEND_PORT"]:
            self.assertIn(int(conf["FRONTEND_PORT"]), ae.DOCKER_PORTS)


class KubeSecretsPut(unittest.TestCase):
    def test_replaces_the_whole_secret_with_base64_data(self):
        seen = {}

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b"{}"

        def urlopen(request, context=None, timeout=None):
            seen.update(url=request.full_url, method=request.get_method(), headers=dict(request.header_items()))
            seen["body"] = json.loads(request.data.decode("utf-8"))
            return Response()

        writer = ae.KubeSecrets("https://10.43.0.1:443", "aegisrite", "tok", None, urlopen=urlopen)
        writer.put("aegis-config", {"LOG_LEVEL": "info"})
        self.assertEqual(seen["method"], "PUT")
        self.assertEqual(seen["url"], "https://10.43.0.1:443/api/v1/namespaces/aegisrite/secrets/aegis-config")
        self.assertEqual(seen["headers"]["Authorization"], "Bearer tok")
        self.assertEqual(seen["body"]["kind"], "Secret")
        self.assertEqual(base64.b64decode(seen["body"]["data"]["LOG_LEVEL"]).decode(), "info")


if __name__ == "__main__":
    unittest.main()
