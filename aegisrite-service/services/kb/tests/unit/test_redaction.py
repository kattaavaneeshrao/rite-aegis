from __future__ import annotations

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from aegis_kb.redaction import Redactor, Severity, sanitize
from aegis_kb.redaction import validators as v
from tests.fake_secrets import fake_private_key

R = Redactor()


def red(text: str) -> str:
    return R.redact(text).text


# ---- validators ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "card", ["4111111111111111", "5555555555554444", "378282246310005", "6011111111111117"]
)
def test_valid_cards(card: str) -> None:
    assert v.is_payment_card(card)


@pytest.mark.parametrize(
    "value",
    ["4111111111111112", "2026100811582200", "1700000000000", "123456789012345", "0000000000000000"],
)
def test_not_cards(value: str) -> None:
    assert not v.is_payment_card(value)


def test_iban_checksum() -> None:
    assert v.is_iban("GB82 WEST 1234 5698 7654 32")
    assert v.is_iban("DE89370400440532013000")
    assert not v.is_iban("GB82 WEST 1234 5698 7654 33")
    assert not v.is_iban("XX00")


def test_aadhaar_verhoeff() -> None:
    assert v.verhoeff_ok("2363")  # known Verhoeff-valid number
    assert v.is_aadhaar("2345 6789 0124") is v.verhoeff_ok("234567890124")
    assert not v.is_aadhaar("1234 5678 9012")  # first digit 0/1 is never issued


def test_nino_and_pan() -> None:
    assert v.is_uk_nino("AB 12 34 56 C")
    assert not v.is_uk_nino("BG123456A")
    assert v.is_pan("ABCPE1234F")
    assert not v.is_pan("ABCDE1234F")  # 4th letter D is not a holder type


# ---- secrets ---------------------------------------------------------------------------------

MADE_UP = "abcd1234" + "efgh5678"  # joined here, so no line looks like a real credential


@pytest.mark.parametrize(
    ("raw", "secret"),
    [
        ("db.password=hunter2xyz", "hunter2xyz"),
        (f'{{"api_key": "{MADE_UP}"}}', MADE_UP),
        ("client_secret: s3cr3t-value", "s3cr3t-value"),
        (f"access_token = 'tok_{MADE_UP}'", MADE_UP),
        ("Authorization: Bearer abc.def-ghi_jkl123456", "abc.def-ghi_jkl123456"),
        ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "dXNlcjpwYXNzd29yZA"),
        ("AWS key AKIAIOSFODNN7EXAMPLE here", "AKIAIOSFODNN7EXAMPLE"),
        ("key sk-proj1234567890abcdefgh", "sk-proj1234567890abcdefgh"),
        ("ghp_" + "a" * 36, "a" * 36),
        ("jdbc:oracle:thin:@//host:1521/svc user=scott/tiger@db01:1521/ORCL", "tiger"),
        ("postgres://app:p4ssw0rd@db.internal:5432/aegis", "p4ssw0rd"),
        ("jdbc:postgresql://scott:tiger99@db:5432/x", "tiger99"),
        ("AccountKey=abcDEF123+/==;EndpointSuffix=core", "abcDEF123"),
        ("BIPSessionToken [A1B2C3D4E5] failed", "A1B2C3D4E5"),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjMifQ.SflKxwRJSMeKKF2QT4fw", "SflKxwRJSMeKKF2QT4fw"),
    ],
)
def test_secrets_are_removed(raw: str, secret: str) -> None:
    out = red(raw)
    assert secret not in out, out
    assert "[REDACTED" in out


def test_private_key_block_is_critical_and_quarantines() -> None:
    text = "intro\n" + fake_private_key("MIIEow\nabc") + "\ntail"
    res = R.redact(text)
    assert "MIIEow" not in res.text and "tail" in res.text
    assert res.critical == 1
    assert res.quarantine_reason(5) == "private_key_material"


def test_truncated_private_key_is_still_redacted() -> None:
    res = R.redact("-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkq")
    assert "MIIEvQ" not in res.text


@pytest.mark.parametrize(
    "benign",
    [
        "token: expired",  # prose, too short to be a secret
        "password: <your-password>",
        "password=${DB_PASSWORD}",
        "api_key={{ api_key }}",
        "max_tokens=800",
        "The token was refreshed",
        "secret: ***",
        "password: [REDACTED:SECRET]",
    ],
)
def test_placeholders_and_prose_are_left_alone(benign: str) -> None:
    assert red(benign) == benign


def test_secret_key_is_kept_so_logs_stay_readable() -> None:
    assert red("password=hunter2xyz retry=3") == "password=[REDACTED:SECRET] retry=3"
    assert red('"password": "hunter2xyz"') == '"password": "[REDACTED:SECRET]"'


# ---- identifiers -----------------------------------------------------------------------------


def test_cards_ibans_and_national_ids() -> None:
    assert "[REDACTED:PAYMENT_CARD]" in red("card 4111 1111 1111 1111 declined")
    assert "[REDACTED:PAYMENT_CARD]" in red("card 4111-1111-1111-1111")
    assert "[REDACTED:IBAN]" in red("pay GB82 WEST 1234 5698 7654 32 today")
    assert "[REDACTED:NATIONAL_ID]" in red("SSN 123-45-6789")
    assert "[REDACTED:NATIONAL_ID]" in red("NI AB 12 34 56 C")
    assert "[REDACTED:NATIONAL_ID]" in red("PAN ABCPE1234F on file")


def test_invalid_ssn_shapes_not_redacted() -> None:
    for s in ["000-12-3456", "666-12-3456", "900-12-3456", "123-00-4567", "123-45-0000"]:
        assert red(s) == s


@pytest.mark.parametrize(
    "benign",
    [
        "2026-10-08T11:58:22.408Z request 2404",
        "epoch 1700000000000 ms",
        "20261008115822 table AP_INVOICES_ALL",
        "ORA-12899: value too large for column",
        "HTTP 502 after 3 retries, 1048576 rows",
        "version 3.7.0.1 released",
        "01J9Z8X4K2M3N4P5Q6R7S8T9V0",  # ULID
        "ae4f1c5e-9c3b-4c31-8f7a-0123456789ab",  # UUID
        "ABCDE1234F",  # PAN-shaped but invalid holder type
    ],
)
def test_log_noise_is_not_mistaken_for_pii(benign: str) -> None:
    assert red(benign) == benign


# ---- personal data ----------------------------------------------------------------------------


def test_emails_phones_ips_are_low_severity() -> None:
    res = R.redact("mail jane.doe@example.com or +1 (415) 555-2671 from 10.20.30.40 / 415-555-2671")
    assert "jane.doe" not in res.text
    assert "10.20.30.40" not in res.text
    assert "555-2671" not in res.text
    assert res.high == 0 and res.by_severity[Severity.LOW] >= 4
    assert res.detected_sensitivity == 1  # low-severity findings do not raise sensitivity


def test_invalid_ip_and_version_untouched() -> None:
    assert red("addr 999.1.1.1") == "addr 999.1.1.1"
    assert red("version 3.7.0.1") == "version 3.7.0.1"
    assert red("192.168.100.1000 is not an ip") == "192.168.100.1000 is not an ip"


def test_high_findings_raise_sensitivity_and_quarantine_by_count() -> None:
    text = "\n".join(f"password=secret{i}value" for i in range(6))
    res = R.redact(text)
    assert res.high == 6 and res.detected_sensitivity == 2
    assert res.quarantine_reason(5) and "sensitive_content" in res.quarantine_reason(5)  # type: ignore[operator]
    assert res.quarantine_reason(0) is None  # threshold 0 disables count-based quarantine


# ---- per-product patterns ------------------------------------------------------------------------


def test_masked_columns_and_extra_patterns() -> None:
    r = Redactor(masked_columns=["SALARY", "ssn_hash"], extra_patterns={"client_code": r"\bCLI-\d{6}\b"})
    out = r.redact('SALARY=120000 and {"ssn_hash": "abc123def"} for CLI-445566').text
    assert "120000" not in out and "abc123def" not in out and "CLI-445566" not in out
    assert "[REDACTED:CLIENT_CODE]" in out
    assert r.fingerprint != R.fingerprint  # different pattern set => different fingerprint


# ---- sanitising / fingerprint -------------------------------------------------------------------


def test_invisible_characters_cannot_evade_patterns() -> None:
    sneaky = "pass​word=hunter2xyz"
    assert "hunter2xyz" not in red(sneaky)
    assert sanitize("a\u202ebc\x00d\r\ne") == "abcd\ne"


def test_fingerprint_is_stable_and_version_has_label() -> None:
    assert Redactor().fingerprint == Redactor().fingerprint
    assert R.version.startswith("r1-") and len(R.version) == 11


def test_redact_json_walks_nested_values() -> None:
    out = R.redact_json({"a": ["mail x@y.io", 3], "b": {"c": "password=abcdefgh1"}})
    assert out["a"][0] == "mail [REDACTED:EMAIL]" and out["a"][1] == 3
    assert "abcdefgh1" not in out["b"]["c"]


# ---- properties ---------------------------------------------------------------------------------


@settings(max_examples=200, deadline=None)
@given(st.text(max_size=400))
def test_redaction_is_idempotent_and_total(text: str) -> None:
    once = red(text)
    assert red(once) == once


@settings(max_examples=100, deadline=None)
@given(st.from_regex(r"[A-Za-z0-9]{8,20}", fullmatch=True))
def test_any_password_value_never_survives(value: str) -> None:
    out = red(f"password={value} ok")
    assert value not in out
