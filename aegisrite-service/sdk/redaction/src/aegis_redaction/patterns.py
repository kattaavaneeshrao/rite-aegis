"""The redaction pattern library (TRD 8.1 step 4, extended from Sentinel's masking.py).

Order matters: structured secrets first, then credentials in URLs, then checksummed identifiers,
then the low-severity personal data (emails, phones, IPs). Every rule has a severity:

* ``critical``: a private key block. The whole document is quarantined for review.
* ``high``: secrets and national / financial identifiers. Raises the document's sensitivity;
  many of them quarantine the document (``Settings.quarantine_high_findings``).
* ``low``: emails, phone numbers, IP addresses. Redacted, no other consequence.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from aegis_redaction import validators as v


class Severity(StrEnum):
    LOW = "low"
    HIGH = "high"
    CRITICAL = "critical"


Replacer = Callable[[re.Match[str]], str | None]
"""Returns the replacement text, or None to leave the match untouched (validator failed)."""


@dataclass(frozen=True)
class Rule:
    kind: str
    pattern: re.Pattern[str]
    severity: Severity
    replace: Replacer

    @property
    def source(self) -> str:
        return f"{self.kind}|{self.severity}|{self.pattern.pattern}|{self.pattern.flags}"


def token(kind: str) -> str:
    return f"[REDACTED:{kind}]"


def const_replacer(kind: str) -> Replacer:
    t = token(kind)
    return lambda _m: t


def _validated(kind: str, check: Callable[[str], bool], group: int = 0) -> Replacer:
    t = token(kind)
    return lambda m: t if check(m.group(group)) else None


_PLACEHOLDER = re.compile(
    r"""^(?:<[^>]*>|\$\{[^}]*\}|\{\{.*\}\}|%\w+%|\*{3,}|x{4,}|X{4,}|\.{3,}|
        \[REDACTED[^\]]*\]|‹masked›|null|none|true|false|your[_-].*|example.*|changeme)$""",
    re.VERBOSE | re.IGNORECASE,
)

# --- secret assignments -----------------------------------------------------------------------
# key: a name containing password / secret / token / api key ..., anywhere in it: DB_PASSWORD,
# SECRET_KEY, secretKey, client_secret, JWT_SECRET_KEY, spring.datasource.password.
# sep: = or : or JSON "key": "value", or their URL-encoded forms (%3D, %3A, double-encoded %253D).
#
# The key starts only where a name starts (nothing of [\w.-] before it) and both ends are
# bounded, so a long dotted or hyphenated line costs linear time, not quadratic. After the
# keyword the name may go on only past a separator or a capital (SECRET_KEY, secretKey), so
# ordinary words that merely begin with one (secretary, tokenizer) are not keys.
_SECRET_WORDS = (
    r"password|passwd|pwd|passphrase|secret|credentials?|api[_-]?key|access[_-]?key|private[_-]?key|"
    r"signing[_-]?key|encryption[_-]?key|master[_-]?key|client[_-]?key|auth[_-]?ident|"
    r"(?:auth|access|refresh|bearer|session|id)?[_-]?token"
)
_KEY_CORE = (
    r"(?<![\w.\-])([\w.\-]{0,64}?(?:" + _SECRET_WORDS + r")"
    r"(?:[_.\-][\w.\-]{0,32}|(?-i:[A-Z])[\w.\-]{0,32})?)"
)
_SECRET_KEY = "(?i)" + _KEY_CORE
# Between key and value: = : => , (setProperty("password", "x"), define('DB_PASSWORD', 'x')), with the
# key's own quote in front, plain or backslash-escaped (JSON inside a JSON log message: \"password\":\"x\").
_SEP = r"""(\\*["']?\s*(?:=>|[=:]|%(?:25)?3[DdAa])\s*|\\*["']\s*(?:[:,]|=>)\s*)"""
_SECRET_VALUE = (
    _SEP + r"""(?:"([^"\n]*)"|'([^'\n]*)'|(\\+")((?:(?!\\+")[^\n]){0,512})(\\+")"""
    r"""|(\[REDACTED:[A-Z_]+\]|\$\{[^}\n]*\}|\{\{[^}\n]*\}\}|<[^>\n]*>|[^\s"',;&)}\]]+))"""
)
_SECRET_RE = re.compile(_SECRET_KEY + _SECRET_VALUE)
_WEAK_KEYS = re.compile(r"token|api[_-]?key|access[_-]?key|credential|client[_-]?key", re.IGNORECASE)
# DB_PASS, MYSQL_PWD-style names: "pass" is a word of its own only after a separator or at the start.
_PASS_RE = re.compile(r"(?i)(?<![\w.\-])((?:[\w.\-]{0,40}?[_.\-])?pass)(?![A-Za-z])" + _SECRET_VALUE)
# SOME_VENDOR_KEY=...: upper-case env names ending in _KEY (PRIMARY_KEY=id must survive).
_ENV_KEY_RE = re.compile(r"(?<![\w.\-])([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_KEY)(?!\w)" + _SECRET_VALUE)
# Java-properties style, whitespace as the separator: ossrhPassword s3cr3t / signing.keyPassword s3cr3t
_PROP_WS_RE = re.compile(
    r"(?m)^([ \t]*[\w.\-]*(?:[._\-](?i:password|passwd|secret|passphrase|token)"
    r"|[a-z](?:Password|Passwd|Secret|Passphrase|Token))[ \t]+)([^\s\"'#=:]\S{5,})[ \t]*$"
)
# YAML: a password whose value runs to the end of the line, or sits in a block scalar (>- or |)
_YAML_WORDS = r"(?:password|passwd|passphrase|secret)"
_YAML_PLAIN_RE = re.compile(
    r"(?mi)^([ \t]*(?:-[ \t]+)?[\w.\-]{0,40}" + _YAML_WORDS + r"[\w.\-]{0,20}[ \t]*:[ \t]+)"
    r"([^\s\"'#{\[<$&>|][^\n]*?)[ \t]*$"
)
_YAML_BLOCK_RE = re.compile(
    r"(?mi)^([ \t]*)([\w.\-]{0,40}" + _YAML_WORDS + r"[\w.\-]{0,20}[ \t]*:[ \t]*[>|][+\-]?\d?)[ \t]*\n"
    r"((?:\1[ \t]+[^\n]*(?:\n|$))+)"
)
# XML / HTML-escaped XML: <password>x</password>, &lt;apiKey&gt;x&lt;/apiKey&gt;
_XML_TAG = r"([\w.\-:]{0,40}?(?i:" + _SECRET_WORDS + r"|master)[\w.\-:]{0,20})"
_XML_RE = re.compile(r"(?i)(<" + _XML_TAG + r"(?:\s[^<>]{0,200})?>)([^<\n]{1,512}?)(</\2\s*>)")
_XML_ESC_RE = re.compile(
    r"(?i)(&lt;"
    + _XML_TAG
    + r"(?:\s(?:(?!&gt;)[^<\n]){0,200})?&gt;)((?:(?!&lt;)[^<\n]){1,512}?)(&lt;/\2\s*&gt;)"
)
# "auth": "<base64 user:password>" as in .docker/config.json
_AUTH_FIELD_RE = re.compile(
    r"""(?i)(?<![\w.\-])(\\*["']auth\\*["']\s*:\s*\\*["'])([A-Za-z0-9+/=_\-]{16,})(?=\\*["'])"""
)
# Unix password hashes (htpasswd, /etc/shadow): $apr1$..., $2y$..., $6$...
_PW_HASH = re.compile(r"(?<![\w$])\$(?:apr1|1|5|6|2[abxy])\$[./A-Za-z0-9$]{8,}")

# --- cookies and session ids -------------------------------------------------------------------
# A Cookie or Set-Cookie header's whole value: every cookie in it can be a live session.
_COOKIE = re.compile(r"""(?i)(?<![\w\-])((?:set-)?cookie)(["']?\s*[:=]\s*["']?)([^"'\r\n]+)""")
_SESSION_ID = re.compile(
    r"""(?i)(?<![\w.\-])(jsessionid|phpsessid|asp\.net_sessionid|session[_-]?id|connect\.sid)"""
    r"""(\s*=\s*)([^\s;,&"']{8,})"""
)
# Query parameters that carry a secret under a short, generic name: ?key=..., &signature=...
_QUERY_SECRET = re.compile(r"""(?i)([?&;](?:key|signature|auth|code))=([^&\s#"']{8,})""")


def _secret_ok(key: str, value: str | None) -> bool:
    if value is None or not value.strip() or _PLACEHOLDER.match(value.strip()):
        return False
    if re.fullmatch(r"[>|][+\-]?\d?", value.strip()):  # a YAML block-scalar header, not the value
        return False
    # token / key names are common in prose ("token: expired"); demand something secret-looking
    return not (_WEAK_KEYS.search(key) and len(value) < 8)


def _secret_value(m: re.Match[str]) -> str | None:
    """The value in a _SECRET_VALUE match: double-quoted, single-quoted, escaped-quoted or bare."""
    for i in (3, 4, 6, 8):
        if m.group(i) is not None:
            return m.group(i)
    return None


def _mask_value(m: re.Match[str]) -> str:
    key, sep = m.group(1), m.group(2)
    t = token("SECRET")
    if m.group(3) is not None:
        return f'{key}{sep}"{t}"'
    if m.group(4) is not None:
        return f"{key}{sep}'{t}'"
    if m.group(5) is not None:
        return f"{key}{sep}{m.group(5)}{t}{m.group(7)}"
    return f"{key}{sep}{t}"


def _secret_repl(m: re.Match[str]) -> str | None:
    return _mask_value(m) if _secret_ok(m.group(1), _secret_value(m)) else None


def _pass_repl(m: re.Match[str]) -> str | None:
    value = _secret_value(m)
    # "pass=ok", "pass: 12": a bare outcome word is not a password
    if value is None or len(value.strip()) < 4 or re.fullmatch(r"[a-z]+", value.strip()):
        return None
    return _mask_value(m) if _secret_ok("pass", value) else None


def _env_key_repl(m: re.Match[str]) -> str | None:
    value = _secret_value(m)
    if value is None or len(value) < 12 or not (re.search(r"\d", value) and re.search(r"[A-Za-z]", value)):
        return None
    return _mask_value(m) if _secret_ok("api_key", value) else None


def _auth_header_repl(m: re.Match[str]) -> str | None:
    # "Authorization: required for this endpoint": a short all-letter word is prose, not a credential
    if re.fullmatch(r"[A-Za-z]{1,19}", m.group(2)):
        return None
    return f"{m.group(1)}{token('TOKEN')}"


def _xml_repl(m: re.Match[str]) -> str | None:
    if not _secret_ok(m.group(2), m.group(3)):
        return None
    return f"{m.group(1)}{token('SECRET')}{m.group(4)}"


def _yaml_plain_repl(m: re.Match[str]) -> str | None:
    return f"{m.group(1)}{token('SECRET')}" if _secret_ok("password", m.group(2)) else None


def _yaml_block_repl(m: re.Match[str]) -> str:
    indent = re.match(r"[ \t]*", m.group(3))
    pad = indent.group(0) if indent else "  "
    return f"{m.group(1)}{m.group(2)}\n{pad}{token('SECRET')}\n"


def _prop_ws_repl(m: re.Match[str]) -> str | None:
    return f"{m.group(1)}{token('SECRET')}" if _secret_ok("password", m.group(2)) else None


# --- tokens and keys ---------------------------------------------------------------------------

# Also URL-encoded, as in a logged redirect: Authorization%3A%20Bearer%20abc... (there the
# word follows "%20", so it starts after any non-letter rather than at a word boundary).
_AUTH_BEARER = re.compile(r"(?i)(?<![a-z])bearer(?:\s+|%20|\+)[A-Za-z0-9._~+/=\-%]{8,}")
_AUTH_BASIC = re.compile(r"(?i)(?<![a-z])basic(?:\s+|%20|\+)[A-Za-z0-9+/%]{8,}={0,2}")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}")
_BIP_TOKEN = re.compile(r"(?i)(BIPSessionToken\s*\[)[^\]]+(\])")
_AUTH_HEADER = re.compile(
    r"""(?i)((?:proxy-)?authorization(?:\\*["'])?\s*[:=]\s*(?:\\*["'])?)(?:(?:token|digest|ntlm|negotiate|apikey|api-key|"""
    r"""hmac|aws4-hmac-sha256|[a-z][\w\-]{1,20})\s+)?([A-Za-z0-9._~+/=\-%]{8,})"""
)
_AZURE = re.compile(r"""(?i)\b(AccountKey|SharedAccessSignature|sig)=([^;&\s"']+)""")
_PRIVATE_KEY = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY(?: BLOCK)?-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY(?: BLOCK)?-----|\Z)"
)
# PuTTY .ppk: no BEGIN/END lines, the key is the base64 lines after Private-Lines
_PPK_KEY = re.compile(r"(?m)^Private-Lines:[ \t]*\d+[ \t]*\n(?:[A-Za-z0-9+/=]{16,}[ \t]*(?:\n|$))+")
# AWS secret access key (40 chars) right beside an access key id, in either order
_AWS_PAIR = re.compile(
    r"\b((?:AKIA|ASIA)[0-9A-Z]{16})([\s,;:\"'=|]{1,12})(?<![A-Za-z0-9/+])([A-Za-z0-9/+]{40})(?![A-Za-z0-9/+=])"
)
_AWS_PAIR_REV = re.compile(
    r"(?<![A-Za-z0-9/+])([A-Za-z0-9/+]{40})(?![A-Za-z0-9/+=])([\s,;:\"'=|]{1,12})\b((?:AKIA|ASIA)[0-9A-Z]{16})\b"
)
_API_KEYS = re.compile(
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"  # AWS access key id
    r"|\bsk-[A-Za-z0-9_-]{16,}"  # OpenAI-style
    r"|\bgh[pousr]_[A-Za-z0-9]{30,}\b"  # GitHub tokens
    r"|\bgithub_pat_[A-Za-z0-9_]{40,}"
    r"|\bglpat-[A-Za-z0-9_-]{20,}"  # GitLab
    r"|\bxox[a-z]-[A-Za-z0-9-]{10,}|\bxapp-\d-[A-Za-z0-9-]{10,}"  # Slack
    r"|https://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_-]{8,}"  # Slack webhook
    r"|\b[sr]k_(?:live|test)_[A-Za-z0-9]{10,}|\bwhsec_[A-Za-z0-9]{16,}"  # Stripe
    r"|\bnpm_[A-Za-z0-9]{30,}"  # npm
    r"|\bpypi-[A-Za-z0-9_-]{50,}"  # PyPI
    r"|\bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{16,}"  # SendGrid
    r"|\bhv[sbr]\.[A-Za-z0-9_-]{12,}"  # HashiCorp Vault
    r"|\bs\.(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[a-z])[A-Za-z0-9]{24}\b"  # Vault, legacy
    r"|\bhf_[A-Za-z0-9]{30,}|\bGOCSPX-[A-Za-z0-9_-]{20,}"  # Hugging Face, Google OAuth
    r"|\bAIza[0-9A-Za-z_-]{35}\b"  # Google API key
)

# --- credentials embedded in URLs / connect strings ------------------------------------------
# A raw password may hold @ and /, so it runs to the last @ that a host follows; the user may be
# empty (://:secret@host, as Redis has it). Schemes start only where a word starts, and every part is
# bounded, so long dotted lines stay linear.
_URL_CREDS_STRICT = re.compile(
    r"(?<![A-Za-z0-9+.\-])([A-Za-z][A-Za-z0-9+.\-]{0,30}://)([^\s:/@\"'<>]{0,128}):"
    r"([^\s\"'<>]{0,256})@(?=[^\s@/\"'<>])"
)
_JDBC_CREDS = re.compile(r"(jdbc:[^\s\"')/]{0,64}//)([^:@/\s]{1,128}):([^\s\"']{0,256})@(?=[^\s@/\"'])")
_ORACLE_CONNECT = re.compile(
    r"""\b([A-Za-z][\w$#]{0,127})/([^\s/"']{1,256}?)@(?=//?[\w.\-]+|[\w.\-]+(?::\d+)?[/:])"""
)

# --- identifiers -----------------------------------------------------------------------------------
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?\b")
_CARD = re.compile(r"(?<![\d\-.])\d(?:[ -]?\d){12,18}(?![\d\-])")
_SSN = re.compile(r"\b(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}\b")
_NINO = re.compile(r"\b[A-CEGHJ-PR-TW-Z]{2}\s?\d{2}\s?\d{2}\s?\d{2}\s?[A-D]\b")
_AADHAAR_FORMATTED = re.compile(r"(?<![\d\-])[2-9]\d{3}[ -]\d{4}[ -]\d{4}(?![\d\-])")
_AADHAAR_KEYWORD = re.compile(r"(?i)\b(aadhaar|aadhar|uidai|uid)\b(\D{0,12})(\d{12})\b")
_PAN = re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")

# --- personal data ---------------------------------------------------------------------------------
# Starts only where an address starts, with RFC 5321's 64-character local part, so a long
# dotted line without an @ is passed over in linear time.
_EMAIL = re.compile(
    r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9\-]{1,63}"
    r"(?:\.[A-Za-z0-9\-]{1,63}){0,8}\.[A-Za-z]{2,24}\b"
)
_PHONE_INTL = re.compile(
    r"(?<![\w+])\+\d{1,3}[ .\-]?(?:\(\d{1,4}\)[ .\-]?)?\d{1,4}(?:[ .\-]?\d{2,4}){1,4}(?![\d])"
)
_PHONE_US = re.compile(r"(?<![\d.\-])(?:\(\d{3}\)[ .\-]?|\d{3}[.\-])\d{3}[.\-]\d{4}(?![\d.\-])")
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
_IPV4 = re.compile(rf"(?<![\w.])(?<![Vv]ersion )(?:{_OCTET}\.){{3}}{_OCTET}(?![\w.])")
_HOME_DIR = re.compile(r"/~([^/\s\]]+)/")


def build_default_rules() -> tuple[Rule, ...]:
    r = Rule
    hi, lo, crit = Severity.HIGH, Severity.LOW, Severity.CRITICAL
    return (
        r("PRIVATE_KEY", _PRIVATE_KEY, crit, const_replacer("PRIVATE_KEY")),
        r("PRIVATE_KEY", _PPK_KEY, crit, lambda _m: f"Private-Lines: 0\n{token('PRIVATE_KEY')}\n"),
        r("API_KEY", _AWS_PAIR, hi, lambda m: f"{m.group(1)}{m.group(2)}{token('SECRET')}"),
        r("API_KEY", _AWS_PAIR_REV, hi, lambda m: f"{token('SECRET')}{m.group(2)}{m.group(3)}"),
        r("YAML_SECRET", _YAML_BLOCK_RE, hi, _yaml_block_repl),
        r("YAML_SECRET", _YAML_PLAIN_RE, hi, _yaml_plain_repl),
        r("COOKIE", _COOKIE, hi, lambda m: f"{m.group(1)}{m.group(2)}{token('COOKIE')}"),
        r("SESSION_ID", _SESSION_ID, hi, lambda m: f"{m.group(1)}{m.group(2)}{token('SESSION')}"),
        r("SECRET", _XML_RE, hi, _xml_repl),
        r("SECRET", _XML_ESC_RE, hi, _xml_repl),
        r("SECRET", _SECRET_RE, hi, _secret_repl),
        r("SECRET", _PASS_RE, hi, _pass_repl),
        r("SECRET", _ENV_KEY_RE, hi, _env_key_repl),
        r("SECRET", _PROP_WS_RE, hi, _prop_ws_repl),
        r("SECRET", _AUTH_FIELD_RE, hi, lambda m: f"{m.group(1)}{token('SECRET')}"),
        r("PASSWORD_HASH", _PW_HASH, hi, const_replacer("PASSWORD_HASH")),
        r("SECRET", _QUERY_SECRET, hi, lambda m: f"{m.group(1)}={token('SECRET')}"),
        r("BEARER_TOKEN", _AUTH_BEARER, hi, lambda _m: f"Bearer {token('TOKEN')}"),
        r("BASIC_AUTH", _AUTH_BASIC, hi, lambda _m: f"Basic {token('TOKEN')}"),
        r("AUTH_HEADER", _AUTH_HEADER, hi, _auth_header_repl),
        r("JWT", _JWT, hi, const_replacer("JWT")),
        r("BIP_SESSION_TOKEN", _BIP_TOKEN, hi, lambda m: f"{m.group(1)}{token('TOKEN')}{m.group(2)}"),
        r("CLOUD_KEY", _AZURE, hi, lambda m: f"{m.group(1)}={token('KEY')}"),
        r("API_KEY", _API_KEYS, hi, const_replacer("API_KEY")),
        r("URL_CREDENTIALS", _JDBC_CREDS, hi, lambda m: f"{m.group(1)}{token('CREDENTIALS')}@"),
        r("URL_CREDENTIALS", _URL_CREDS_STRICT, hi, lambda m: f"{m.group(1)}{token('CREDENTIALS')}@"),
        r("DB_CREDENTIALS", _ORACLE_CONNECT, hi, lambda m: f"{m.group(1)}/{token('CREDENTIALS')}@"),
        r("IBAN", _IBAN, hi, _validated("IBAN", v.is_iban)),
        r("PAYMENT_CARD", _CARD, hi, _validated("PAYMENT_CARD", v.is_payment_card)),
        r("NATIONAL_ID", _SSN, hi, const_replacer("NATIONAL_ID")),
        r("NATIONAL_ID", _NINO, hi, _validated("NATIONAL_ID", v.is_uk_nino)),
        r("NATIONAL_ID", _AADHAAR_FORMATTED, hi, _validated("NATIONAL_ID", v.is_aadhaar)),
        r(
            "NATIONAL_ID",
            _AADHAAR_KEYWORD,
            hi,
            lambda m: (
                f"{m.group(1)}{m.group(2)}{token('NATIONAL_ID')}" if v.verhoeff_ok(m.group(3)) else None
            ),
        ),
        r("NATIONAL_ID", _PAN, hi, _validated("NATIONAL_ID", v.is_pan)),
        r("EMAIL", _EMAIL, lo, const_replacer("EMAIL")),
        r("PHONE", _PHONE_INTL, lo, _validated("PHONE", v.phone_digit_count_ok)),
        r("PHONE", _PHONE_US, lo, const_replacer("PHONE")),
        r("IP_ADDRESS", _IPV4, lo, const_replacer("IP")),
        r("HOME_DIR", _HOME_DIR, lo, lambda _m: f"/~{token('USER')}/"),
    )


_SECRET_KEY_FULL = re.compile(_SECRET_KEY + r"$")


def secret_key_value_ok(key: str, value: str) -> bool:
    """True when a structured field (a JSON key and its string value) holds a secret to mask."""
    return bool(_SECRET_KEY_FULL.match(key)) and _secret_ok(key, value)
