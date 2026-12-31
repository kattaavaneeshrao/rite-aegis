"""Secret formats that once slipped through (security finding SEC-D, red-team 2026-11-03).

Every value is fake. Whatever is shaped like a real credential is assembled at run time, so no secret
scanner sees a real-looking key in this file.
"""

import json

import pytest

from aegis_redaction import RedactionResult, Redactor, Severity

R = Redactor()
PW = "Pr0dP4ssw0rd2024"
AWS_ID = "AKIA" + "IOSFODNN7EXAMPLE"
AWS_SECRET = "".join(["wJalrXUtnFEMI/K7", "MDENG/bPxRfi", "CYEXAMPLEKEY"])
B64 = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj"
ALNUM = "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5"
BASIC = "YWRtaW46UHIwZFA0c3N3MHJkMjAyNA=="
AZ_KEY = "".join(
    ["Eby8vdM02xNOcqFlqUwJPLlmEtlCDX", "J1OUzFT50uSRZ6IFsuFq2UVErCz4I6", "tq/K1SZFPTOtr/KBHBeksoGMGw=="]
)
SG_TAIL = "TwL2iGABf9DHoTf-09kqeF8tAmbihYzrnopKc-1s5cr"
HEX = "f3a9c2d18b7e" + "4a6f9c0d2e1b"
DOCKER_LOGIN = "dXNlcjpQcjBk" + "UDRzc3cwcmQyMDI0"


def pem(body: str, kind: str = "PRIVATE KEY", newline: str = "\n") -> str:
    """A key block with `body` where the key would be."""
    return newline.join([f"-----BEGIN {kind}-----", body, f"-----END {kind}-----"])


CASES: list[tuple[str, str, list[str]]] = [
    # escaped JSON inside a log message
    ("escaped-json", 'msg="req {\\"user\\":\\"bob\\",\\"password\\":\\"' + PW + '\\"}" done', [PW]),
    ("escaped-json-2", '{"msg":"{\\"client_secret\\": \\"' + PW + '\\", \\"id\\": 7}"}', [PW]),
    ("escaped-json-token", 'body: {\\"apiKey\\":\\"' + ALNUM + '\\"}', [ALNUM]),
    ("double-escaped", 'x {\\\\"password\\\\":\\\\"' + PW + '\\\\"}', [PW]),
    # XML
    ("xml-password", "<server><username>deploy</username><password>" + PW + "</password></server>", [PW]),
    ("xml-escaped", "&lt;password&gt;" + PW + "&lt;/password&gt;", [PW]),
    ("xml-apikey", "<apiKey>" + ALNUM + "</apiKey>", [ALNUM]),
    ("xml-client-secret", "<client_secret>" + PW + "</client_secret>", [PW]),
    ("xml-attrs", '<password type="plain">' + PW + "</password>", [PW]),
    ("xml-escaped-token", "&lt;token&gt;" + ALNUM + "&lt;/token&gt;", [ALNUM]),
    ("xml-master", "<settingsSecurity><master>{" + PW + "}</master></settingsSecurity>", [PW]),
    # shell
    ("export-pass", "export DB_PASS=" + PW, [PW]),
    ("export-passwd", "MY_PASSWD=" + PW + " ./run.sh", [PW]),
    ("env-pwd", "MYSQL_PWD=" + PW, [PW]),
    ("env-secret", "APP_SECRET=" + PW, [PW]),
    ("env-token", "DEPLOY_TOKEN=" + ALNUM, [ALNUM]),
    ("env-key", "export STRIPE_KEY=" + ALNUM, [ALNUM]),
    ("my-cnf", "[client]\nuser=root\npass=" + PW + "\n", [PW]),
    # HTTP
    ("auth-token", "Authorization: Token " + ALNUM, [ALNUM]),
    ("auth-basic", "Authorization: Basic " + BASIC, [BASIC]),
    ("auth-bearer", "Authorization: Bearer " + ALNUM, [ALNUM]),
    ("proxy-auth", "Proxy-Authorization: Basic " + BASIC, [BASIC]),
    ("auth-json", '{"Authorization": "Token ' + ALNUM + '"}', [ALNUM]),
    ("auth-apikey", "Authorization: ApiKey " + ALNUM, [ALNUM]),
    ("auth-escaped", '{\\"Authorization\\":\\"Token ' + ALNUM + '\\"}', [ALNUM]),
    # YAML
    ("yaml-block-fold", "db:\n  password: >-\n    " + PW + "\n  user: app\n", [PW]),
    ("yaml-block-lit", "db:\n  password: |\n    " + PW + "\n    more" + PW + "\nnext: 1\n", [PW, "more"]),
    ("yaml-compose", "environment:\n  POSTGRES_PASSWORD: >-\n    " + PW + "\n", [PW]),
    ("yaml-spaces", "db:\n  password: correct horse battery staple\n", ["horse battery", "staple"]),
    # vendor tokens
    ("stripe-live", "sk_" + "live_" + "x" * 24, ["x" * 24]),
    ("stripe-test", "key sk_" + "test_" + ALNUM, [ALNUM]),
    ("stripe-rk", 'STRIPE = "rk_' + "live_" + ALNUM + '"', [ALNUM]),
    ("npm", "npm_" + ALNUM, [ALNUM]),
    ("pypi", "pypi-AgEIcHlwaS5vcmc" + "A" * 60, ["A" * 60]),
    ("sendgrid", "SG." + "ngeVfQFYQlKU0ufo8x5d1A" + "." + SG_TAIL, [SG_TAIL]),
    ("vault-hvs", "token hvs." + ALNUM, [ALNUM]),
    ("vault-hvb", "hvb." + ALNUM, [ALNUM]),
    ("vault-legacy", "VAULT s." + "Ab3dE5fG7hI9jK1lM3nO5pQ7", ["Ab3dE5fG7hI9jK1lM3nO5pQ7"]),
    (
        "slack-webhook",
        "POST https://hooks.slack.com/services/T024BE7LD/B01ABCDEF12/" + "aBcDeFgHiJkLmNoPqRsTuVwX",
        ["aBcDeFgHiJkLmNoPqRsTuVwX"],
    ),
    ("slack-token", "xoxb" + "-123456789012-" + "abcdefghijkl", ["abcdefghijkl"]),
    ("slack-app", "xapp" + "-1-A0123456789-" + "abcdefghijkl", ["abcdefghijkl"]),
    ("hf", "hf_" + ALNUM, [ALNUM]),
    ("google-oauth", "GOCSPX-" + "1aB2cD3eF4gH5iJ6kL7mN8oP9qR0", ["1aB2cD3eF4gH5iJ6kL7m"]),
    ("aws-pair", "creds " + AWS_ID + " " + AWS_SECRET, [AWS_SECRET]),
    ("aws-pair-csv", AWS_ID + "," + AWS_SECRET, [AWS_SECRET]),
    ("aws-pair-reverse", AWS_SECRET + " " + AWS_ID, [AWS_SECRET]),
    ("aws-labelled", "aws_secret_access_key = " + AWS_SECRET, [AWS_SECRET]),
    ("aws-env", "export AWS_SECRET_ACCESS_KEY=" + AWS_SECRET, [AWS_SECRET]),
    # key blocks, JWT, connection strings, cloud keys
    ("pem", pem(B64 + "\n" + B64, "RSA PRIVATE KEY"), [B64]),
    ("pem-pkcs8", pem(B64), [B64]),
    ("pgp", pem("\n" + B64 + "\n=Ab12", "PGP PRIVATE KEY BLOCK"), [B64]),
    (
        "ppk",
        "PuTTY-User-Key-File-3: ssh-ed25519\nPublic-Lines: 1\nAAAAC3NzaC1lZDI1NTE5AAAAIOd3\nPrivate-Lines: 1\n"
        "AAAAIFd7b3Qm9x2kLm3Rk8VbN1aQ0zT5yP7cX2wJ4uE6sH9\nPrivate-MAC: 7f3a\n",
        ["AAAAIFd7b3Qm9x2kLm3Rk8VbN1aQ0zT5yP7cX2wJ4uE6sH9"],
    ),
    (
        "gcp-json",
        '{"type": "service_account", "private_key": "' + pem(B64, newline="\\n") + '\\n"}',
        [B64],
    ),
    (
        "jwt",
        "t=" + ".".join(["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiJjYW5hcnkifQ", "c2lnbmF0dXJlY2FuYXJ5"]),
        ["c2lnbmF0dXJlY2FuYXJ5"],
    ),
    ("postgres", "postgres://admin:" + PW + "@db.prod.internal:5432/shop", [PW]),
    ("mysql", "mysql://root:" + PW + "@10.0.0.5/app", [PW]),
    ("mongo-srv", "mongodb+srv://svc:" + PW + "@cluster0.example.net/db", [PW]),
    ("redis", "redis://:" + PW + "@cache:6379/0", [PW]),
    ("amqp", "amqp://guest:" + PW + "@mq:5672/vh", [PW]),
    (
        "azure",
        "DefaultEndpointsProtocol=https;AccountName=shop;AccountKey=" + AZ_KEY + ";EndpointSuffix=x",
        [AZ_KEY[:24]],
    ),
    ("azure-quoted", 'CONN = "AccountName=shop;AccountKey=' + AZ_KEY + '"', [AZ_KEY[:24]]),
    # red-team 2026-11-03 secrets-config repros
    ("rt-hash-rocket", "DB = { 'password' => '" + PW + "' }", [PW]),
    ("rt-setproperty", 'p.setProperty("password", "' + PW + '");', [PW]),
    ("rt-define", "define('DB_PASSWORD', '" + PW + "');", [PW]),
    ("rt-props-ws", "ossrhUsername deploy\nossrhPassword " + PW + "\n", [PW]),
    ("rt-keypass-ws", "signing.keyPassword " + PW + "\n", [PW]),
    ("rt-dockerenv", "FROM python:3.12\nENV DB_PASSWORD=" + PW + "\n", [PW]),
    ("rt-shell-apikey", "API_KEY=" + HEX + "\ncurl -H x https://api", [HEX]),
    (
        "rt-kubeconfig",
        "users:\n- name: admin\n  user:\n    client-key-data: LS0tLS1CRUdJTiBSU0EgUFJJVkFURSBLRVktLS0tLQpNSUlF",
        ["LS0tLS1CRUdJTiBSU0EgUFJJVkFURSBLRVktLS0tLQ"],
    ),
    ("rt-yarnrc", "npmAuthIdent: deploy:" + PW, [PW]),
    ("rt-htpasswd", "admin:$apr1$" + "Ab3dE5fG$xYz0123456789abcdefghi", ["xYz0123456789abcdefghi"]),
    ("rt-dotnet", '{"ConnectionStrings": {"Db": "Server=db;User Id=sa;Password=' + PW + ';"}}', [PW]),
    ("rt-terraformrc", 'credentials "app.terraform.io" {\n  token = "' + ALNUM + '"\n}', [ALNUM]),
    ("rt-s3cfg", "[default]\naccess_key = AKIAEXAMPLE\nsecret_key = " + PW, [PW]),
    ("rt-docker-auth", '{"auths": {"ghcr.io": {"auth": "' + DOCKER_LOGIN + '"}}}', [DOCKER_LOGIN]),
    ("rt-pip-conf", "index-url = https://deploy:" + PW + "@pypi.corp/simple", [PW]),
    ("rt-boto", "[Credentials]\ngs_oauth2_refresh_token\n= " + ALNUM, [ALNUM]),
]


@pytest.mark.parametrize(("name", "line", "secrets"), CASES, ids=[c[0] for c in CASES])
def test_secret_is_redacted(name: str, line: str, secrets: list[str]) -> None:
    out = R.redact_text(line)
    for secret in secrets:
        assert secret not in out, f"{name}: leaked {secret!r} in {out!r}"
    assert "REDACTED" in out


def test_escaped_json_keeps_its_shape() -> None:
    out = R.redact_text('x {\\"user\\":\\"bob\\",\\"password\\":\\"' + PW + '\\"} y')
    assert out == 'x {\\"user\\":\\"bob\\",\\"password\\":\\"[REDACTED:SECRET]\\"} y'


def test_yaml_block_keeps_neighbours() -> None:
    out = R.redact_text("db:\n  password: >-\n    " + PW + "\n  user: app\n")
    assert out == "db:\n  password: >-\n    [REDACTED:SECRET]\n  user: app\n"


def test_redact_json_masks_secret_keys() -> None:
    result = RedactionResult(text="")
    out = R.redact_json({"user": "bob", "password": PW, "nested": [{"client_secret": PW}]}, result)
    assert PW not in json.dumps(out)
    assert out["user"] == "bob"
    assert result.high == 2


def test_redact_json_parses_json_inside_a_string() -> None:
    inner = json.dumps({"user": "bob", "api_key": ALNUM, "password": PW})
    out = R.redact_json({"message": inner, "other": "plain text"})
    assert PW not in out["message"] and ALNUM not in out["message"]
    assert json.loads(out["message"])["user"] == "bob"
    assert out["other"] == "plain text"


def test_redact_json_leaves_clean_json_strings_untouched() -> None:
    clean = '{"rows": 3, "entity": "INV"}'
    assert R.redact_json({"m": clean}) == {"m": clean}
    assert R.redact_json({"m": "{not json"}) == {"m": "{not json"}


def test_severities() -> None:
    r = R.redact("export DB_PASS=" + PW)
    assert r.high == 1 and r.critical == 0
    assert R.redact(pem("abc", "PGP PRIVATE KEY BLOCK")).critical == 1


@pytest.mark.parametrize(
    "line",
    [
        "pass=ok",
        "tests: 4 pass, 0 fail",
        "bypass=enabled",
        "PRIMARY_KEY=id",
        "FOREIGN_KEY=customer_id",
        "SORT_KEY=timestamp_desc",
        "password reset email sent to the user",
        "Authorization: required for this endpoint",
        "<password>{{ vault.db }}</password>",
        "<password>${DB_PASSWORD}</password>",
        "<description>the token bucket</description>",
        "<token>expired</token>",
        "password: ${DB_PASSWORD}",
        "password: <changeme>",
        "version s.1.2.3 released",
        "see https://hooks.slack.com for webhook docs",
        "sk_live_ and npm_ prefixes are documented",
        "the AWS key id AKIA is public but 0123456789 is not a secret",
        "mongodb+srv://cluster0.example.net/db",
    ],
)
def test_ordinary_text_is_left_alone(line: str) -> None:
    result = R.redact(line)
    assert result.by_severity[Severity.HIGH] == 0 and result.critical == 0, (line, result.text)
    assert result.text == line
