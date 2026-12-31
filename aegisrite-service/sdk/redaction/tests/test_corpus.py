"""The zero-leak corpus: no secret below may survive redaction (story 02).

Each case is a line as it could appear in a product log, and the values that must not appear in
the redacted text. The first lines are the observability sample app's start-up canaries, which
must also arrive masked in Loki (docker/observability/smoke.py). When a new leak is found, add
the line here first.
"""

import time

import pytest

from aegis_redaction import CONFIDENTIAL, INTERNAL, REDACTION_LABEL, Redactor, Severity

R = Redactor()

# Every value is fake. The ones shaped like a real credential are joined here, so no line of this file looks like one
# to a secret scanner; the text the tests redact is unchanged.
CANARY = "abcdef0123456789" + "canary"
SIGNED = ".".join(["eyJhbGciOiJIUzI1NiJ9", "eyJzdWIiOiJjYW5hcnkifQ", "c2lnbmF0dXJlY2FuYXJ5"])
LIVE = "sk-live-" + "0123456789abcdefABCDEF0123456789"
AWS_EXAMPLE = "wJalrXUtnFEMI/K7MDENG/bPxRfi" + "CYEXAMPLEKEY"
SHORT = "abcd1234" + "efgh"
NAMED = [
    "s3cr3tvalue123",
    "s3cr3tvalue456",
    SHORT,
    "zz9plural",
    "s3cr3tvalue789",
    "hunter2",
    "abcdef" + "123456",
    "fedcba" + "654321",
]

CORPUS: list[tuple[str, list[str]]] = [
    # docker/observability/sample-app/app.py: the start-up canaries
    (
        f"config dump password=hunter2-canary token={CANARY} "
        "url=postgres://svc:p4ssw0rd-canary@db.internal/app contact=jane.doe@example.com",
        ["hunter2-canary", CANARY, "p4ssw0rd-canary", "jane.doe@example.com"],
    ),
    (
        "payment dump header=Authorization: Bearer canaryBearerToken0123456789 "
        f"jwt={SIGNED} "
        "iban=DE89 3704 0044 0532 0130 00 card=4111 1111 1111 1111",
        [
            "canaryBearerToken0123456789",
            SIGNED,
            "DE89 3704 0044 0532 0130 00",
            "4111 1111 1111 1111",
        ],
    ),
    # RiteSync's JSON log lines, with secrets where a careless log statement would put them
    (
        '{"ts":"2026-10-14T08:24:46.322+00:00","level":"ERROR","service":"ritesync-loader",'
        '"msg":"BIP login failed for user svc_bip password=Sup3rS3cret! at '
        'https://svc_bip:Sup3rS3cret!@fusion.example.com/xmlpserver"}',
        ["Sup3rS3cret!"],
    ),
    (
        "2026-10-14 07:37:16.450 ERROR 1 --- [nio-9098-exec-2] c.r.p.r.configuration.SecurityConfig : "
        "rejected Authorization: Bearer eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl",
        ["eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl"],
    ),
    (
        "jdbc:oracle:thin:loader/Tiger_2026@//db.ritesync.internal:1521/ORCLPDB1 connect failed",
        ["Tiger_2026"],
    ),
    (
        f"calling model with api_key={LIVE} and aws_secret_access_key={AWS_EXAMPLE}",
        [LIVE, AWS_EXAMPLE],
    ),
    # Review of 16 Oct, S3-01: key names that go on after the keyword
    (
        f"SECRET_KEY={NAMED[0]} secretKey={NAMED[1]} DJANGO_SECRET_KEY='{NAMED[2]}' "
        f'JWT_SECRET_KEY: {NAMED[3]} {{"secretKey": "{NAMED[4]}"}} DB_PASSWORD_PROD={NAMED[5]} '
        f"SIGNING_KEY={NAMED[6]} ENCRYPTION_KEY={NAMED[7]}",
        NAMED,
    ),
    # S3-02: raw passwords holding @ or /, an empty user, Oracle's user/password@
    ("postgresql://user:p@ss/word@host:5432/db", ["p@ss", "ss/word", "user:p"]),
    ("postgresql://user:pass/word@host:5432/db", ["pass/word", "user:pass"]),
    ("redis://:p@ss@redis:6379/0", ["p@ss"]),
    ("jdbc:oracle:thin:scott/ti@ger@//db:1521/ORCL", ["ti@ger"]),
    ("jdbc:mysql://app:p@ss@db:3306/x", ["p@ss"]),
    # S3-07: cookies and session ids
    (
        "Cookie: JSESSIONID=ABCDEF0123456789; csrftoken=xyz123456789",
        ["ABCDEF0123456789", "xyz123456789"],
    ),
    ("Set-Cookie: AWSALB=Zm9vYmFyYmF6cXV4; Path=/; HttpOnly", ["Zm9vYmFyYmF6cXV4"]),
    ("cookie=sessionid=abc123def456ghi789", ["abc123def456ghi789"]),
    ("visited with JSESSIONID=ABCDEF0123456789 from the portal", ["ABCDEF0123456789"]),
    # S2-06: URL-encoded secrets and short generic query names
    (
        f"body=user%3Dbob%26password%3Dhunter2 pwd%253Dtiger12 ?client_secret%3D{SHORT}",
        ["hunter2", "tiger12", SHORT],
    ),
    ("redirect=Authorization%3A%20Bearer%20abcdef0123456789", ["abcdef0123456789"]),
    ("GET /items?key=AbCdEf0123456789&page=2", ["AbCdEf0123456789"]),
]


@pytest.mark.parametrize(("line", "secrets"), CORPUS, ids=[f"line{i}" for i in range(len(CORPUS))])
def test_no_secret_survives(line: str, secrets: list[str]) -> None:
    redacted = R.redact_text(line)
    for secret in secrets:
        assert secret not in redacted, f"leaked {secret!r} in {redacted!r}"


def test_ordinary_log_lines_are_left_alone() -> None:
    for line in [
        "loaded 812 rows into table INV_SUPPLY in 342 ms",
        '{"level":"INFO","event":"load.finished","entity_id":"ANC_ABSENCE_CATEGORIES_F","requestId":"5005"}',
        "Connection to node -1 (/127.0.0.1:9) could not be established. Broker may not be available.",
        # words that only begin with a keyword, and URLs without credentials
        "secretary=Bob Jones",
        "tokenizer=whitespace",
        "cookies=3 accepted",
        "https://host.example.com:8443/api/v1/items",
        "https://registry.npmjs.org/@babel/core",
        "token: expired",
        "SID=ORCLPDB1 connected",
    ]:
        result = R.redact(line)
        assert result.by_severity[Severity.HIGH] == 0 and result.critical == 0, result.findings


@pytest.mark.parametrize("unit", ["a.", "a-", "a.b-", "x.sub", "node-ab1-"])
def test_long_dotted_or_hyphenated_lines_take_linear_time(unit: str) -> None:
    """S2-05 / S3-03 / S4-01: a 100,000-character line once took minutes (quadratic
    backtracking in the secret, email and URL rules); now it is milliseconds."""
    line = unit * (100_000 // len(unit))
    started = time.perf_counter()
    R.redact_text(line)
    assert time.perf_counter() - started < 1.0


def test_sensitivity_values_match_aegis_kb() -> None:
    assert (INTERNAL, CONFIDENTIAL) == (1, 2)
    assert R.redact("nothing to see").detected_sensitivity == INTERNAL
    assert R.redact("password=hunter2").detected_sensitivity == CONFIDENTIAL


def test_the_version_is_stable_across_the_move_from_aegis_kb() -> None:
    """kb stamped r1-<fingerprint> on every document before the library moved; the rules moved
    unchanged, so the label is still r1 and redaction is deterministic."""
    assert REDACTION_LABEL == "r1"
    assert Redactor().version == Redactor().version
    assert R.version.startswith("r1-")
