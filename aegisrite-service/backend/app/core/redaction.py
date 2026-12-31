import re
from typing import Any

SENSITIVE_KEY_PATTERNS = [
    re.compile(r"pass(word)?", re.IGNORECASE),
    re.compile(r"secret", re.IGNORECASE),
    re.compile(r"token", re.IGNORECASE),
    re.compile(r"key", re.IGNORECASE),
    re.compile(r"authorization", re.IGNORECASE),
    re.compile(r"credential", re.IGNORECASE),
]

REDACTED_PLACEHOLDER = "[REDACTED]"

# Secrets inside free text, such as evidence log lines: (pattern, replacement). Every pattern
# starts only where a word starts and is bounded, so long dotted lines stay linear (the same
# rules as aegis_redaction's, kept short here).
SENSITIVE_VALUE_PATTERNS = [
    # Bearer tokens anywhere in a string, URL-encoded too (Bearer%20...).
    (
        re.compile(r"(?<![a-z])bearer(?:\s+|%20|\+)[A-Za-z0-9._~+/=%-]+", re.IGNORECASE),
        f"Bearer {REDACTED_PLACEHOLDER}",
    ),
    # Credentials in connection strings: scheme://user:secret@host. The user may be empty and
    # a raw password may hold @ and /, so it runs to the last @ that a host follows.
    (
        re.compile(
            r"(?<![a-z0-9+.-])([a-z][a-z0-9+.-]{0,30}://[^:/\s@]{0,128}):"
            r"([^\s\"'<>]{0,256})@(?=[^\s@/\"'<>])",
            re.IGNORECASE,
        ),
        rf"\1:{REDACTED_PLACEHOLDER}@",
    ),
    # Cookie and Set-Cookie headers: the whole value.
    (
        re.compile(r"(?<![\w-])((?:set-)?cookie)(\s*[:=]\s*)([^\"'\r\n]+)", re.IGNORECASE),
        rf"\1\2{REDACTED_PLACEHOLDER}",
    ),
    # key=value or key: value assignments for secret-looking keys, also where the name goes on
    # past the keyword (SECRET_KEY, secretKey, DB_PASSWORD_PROD) and URL-encoded (%3D).
    (
        re.compile(
            r"(?<![\w.-])([\w.-]{0,64}?(?:password|passwd|pwd|secret|token|api[_-]?key|"
            r"access[_-]?key|signing[_-]?key|encryption[_-]?key|credentials?)"
            r"(?:[_.-][\w.-]{0,32}|(?-i:[A-Z])[\w.-]{0,32})?)"
            r"(\s*(?:[=:]|%(?:25)?3[DdAa])\s*)"
            r"(\"[^\"]*\"|'[^']*'|[^\s,;&]+)",
            re.IGNORECASE,
        ),
        rf"\1\2{REDACTED_PLACEHOLDER}",
    ),
]


def is_sensitive_key(key: str) -> bool:
    """Check if a dictionary key matches any sensitive naming patterns."""
    return any(pattern.search(key) for pattern in SENSITIVE_KEY_PATTERNS)


def redact_text(text: str) -> str:
    """Scrub secrets that appear inside a piece of text."""
    for pattern, replacement in SENSITIVE_VALUE_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def redact_sensitive_data(obj: Any) -> Any:
    """Recursively scrub sensitive keys and secrets inside string values."""
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if is_sensitive_key(str(k)):
                cleaned[k] = REDACTED_PLACEHOLDER
            else:
                cleaned[k] = redact_sensitive_data(v)
        return cleaned
    elif isinstance(obj, list):
        return [redact_sensitive_data(item) for item in obj]
    elif isinstance(obj, tuple):
        return tuple(redact_sensitive_data(item) for item in obj)
    elif isinstance(obj, str):
        return redact_text(obj)
    return obj
