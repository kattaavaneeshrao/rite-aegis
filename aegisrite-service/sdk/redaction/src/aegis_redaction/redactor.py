"""Redactor: runs the pattern library over text, counts findings, decides sensitivity."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from aegis_redaction.patterns import (
    Rule,
    Severity,
    build_default_rules,
    const_replacer,
    secret_key_value_ok,
    token,
)

# Sensitivity levels as plain integers, the same values as aegis-kb's Sensitivity enum.
INTERNAL = 1
CONFIDENTIAL = 2


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


REDACTION_LABEL = "r1"  # bump when the *meaning* of a rule changes; the fingerprint covers the rest

# Zero-width, bidi-control and other invisible characters. Removing them keeps text clean for
# embedding and stops "pass<U+200B>word=" style evasion of the patterns.
# Written as escapes, so the source holds no invisible or bidi characters itself.
_INVISIBLE = re.compile("[\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff\u00ad]")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def sanitize(text: str) -> str:
    """Unicode NFC, drop invisible and control characters, normalise newlines."""
    text = unicodedata.normalize("NFC", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _INVISIBLE.sub("", text)
    return _CONTROL.sub("", text)


@dataclass
class RedactionResult:
    text: str
    findings: Counter[str] = field(default_factory=Counter)  # kind -> count
    by_severity: Counter[Severity] = field(default_factory=Counter)

    @property
    def total(self) -> int:
        return sum(self.findings.values())

    @property
    def critical(self) -> int:
        return self.by_severity[Severity.CRITICAL]

    @property
    def high(self) -> int:
        return self.by_severity[Severity.HIGH]

    @property
    def detected_sensitivity(self) -> int:
        """Low-severity findings (emails, IPs) leave the document internal; secrets and
        identifiers make it confidential even after they are masked."""
        return CONFIDENTIAL if (self.high or self.critical) else INTERNAL

    def merge(self, other: RedactionResult) -> None:
        self.findings.update(other.findings)
        self.by_severity.update(other.by_severity)

    def quarantine_reason(self, high_threshold: int) -> str | None:
        if self.critical:
            return "private_key_material"
        if high_threshold > 0 and self.high >= high_threshold:
            return f"sensitive_content ({self.high} secrets or identifiers redacted)"
        return None


class Redactor:
    def __init__(
        self,
        *,
        rules: Iterable[Rule] | None = None,
        masked_columns: Iterable[str] = (),
        extra_patterns: Mapping[str, str] | None = None,
        label: str = REDACTION_LABEL,
    ) -> None:
        base = list(rules) if rules is not None else list(build_default_rules())
        extra: list[Rule] = []
        cols = sorted({c.strip() for c in masked_columns if c.strip()}, key=str.lower)
        if cols:
            alt = "|".join(re.escape(c) for c in cols)
            col_re = re.compile(
                rf"""(?i)\b({alt})\b(\s*[=:|]\s*|["']\s*:\s*)(?:"([^"\n]*)"|'([^'\n]*)'|([^\s"',;&)}}\]|]+))"""
            )
            extra.append(Rule("MASKED_COLUMN", col_re, Severity.HIGH, _masked_column_repl))
        for name, pattern in sorted((extra_patterns or {}).items()):
            extra.append(Rule(name.upper(), re.compile(pattern), Severity.HIGH, const_replacer(name.upper())))
        # secrets/keys first, product-specific patterns before the low-severity personal data
        idx = next((i for i, r in enumerate(base) if r.severity is Severity.LOW), len(base))
        self._rules: tuple[Rule, ...] = (*base[:idx], *extra, *base[idx:])
        self._label = label
        self._fingerprint = _sha256_hex("\n".join([label, *(r.source for r in self._rules)]))

    @property
    def fingerprint(self) -> str:
        return self._fingerprint

    @property
    def version(self) -> str:
        """Stamped on every document and chunk (TRD 8.1: redaction_version)."""
        return f"{self._label}-{self._fingerprint[:8]}"

    def redact(self, text: str) -> RedactionResult:
        text = sanitize(text)
        result = RedactionResult(text=text)
        for rule in self._rules:
            text = self._apply(rule, text, result)
        result.text = text
        return result

    def redact_text(self, text: str) -> str:
        return self.redact(text).text

    def redact_json(self, value: Any, result: RedactionResult | None = None, *, _nested: bool = False) -> Any:
        """Redact every string inside a JSON-like structure (payload fields, record metadata).

        A string value under a secret-looking key ("password", "client_secret") is masked outright,
        and a string that is itself a JSON object or array (JSON inside a log message) is parsed
        and redacted by key too, one level deep; anything else goes through the text rules."""
        if isinstance(value, str):
            if not _nested:
                nested = _parse_json_container(value)
                if nested is not None:
                    sub = RedactionResult(text="")
                    out = self.redact_json(nested, sub, _nested=True)
                    if sub.total:
                        if result is not None:
                            result.merge(sub)
                        return json.dumps(out, ensure_ascii=False)
            r = self.redact(value)
            if result is not None:
                result.merge(r)
            return r.text
        if isinstance(value, list):
            return [self.redact_json(v, result, _nested=_nested) for v in value]
        if isinstance(value, dict):
            return {k: self._redact_item(k, v, result, _nested) for k, v in value.items()}
        return value

    def _redact_item(self, key: Any, value: Any, result: RedactionResult | None, nested: bool) -> Any:
        if isinstance(value, str) and isinstance(key, str) and secret_key_value_ok(key, value):
            if result is not None:
                result.findings["SECRET"] += 1
                result.by_severity[Severity.HIGH] += 1
            return token("SECRET")
        return self.redact_json(value, result, _nested=nested)

    @staticmethod
    def _apply(rule: Rule, text: str, result: RedactionResult) -> str:
        def repl(m: re.Match[str]) -> str:
            out = rule.replace(m)
            if out is None:
                return m.group(0)
            result.findings[rule.kind] += 1
            result.by_severity[rule.severity] += 1
            return out

        return rule.pattern.sub(repl, text)


def _masked_column_repl(m: re.Match[str]) -> str | None:
    dq, sq, bare = m.group(3), m.group(4), m.group(5)
    value = dq if dq is not None else sq if sq is not None else bare
    if value is None or not value.strip() or value.strip().startswith("[REDACTED"):
        return None
    t = token("MASKED_COLUMN")
    sep = m.group(2)
    if dq is not None:
        return f'{m.group(1)}{sep}"{t}"'
    if sq is not None:
        return f"{m.group(1)}{sep}'{t}'"
    return f"{m.group(1)}{sep}{t}"


def _parse_json_container(text: str) -> Any:
    stripped = text.strip()
    if len(stripped) < 2 or stripped[0] not in "{[":
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict | list) else None
