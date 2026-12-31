"""Validation of user-supplied source configuration. Config is data from users, so it is checked
against an allow-list of keys per source kind before it is stored or used."""

from __future__ import annotations

import json
import re
from typing import Any

from aegis_kb.config import Settings
from aegis_kb.domain import Source, SourceKind
from aegis_kb.errors import ValidationFailed
from aegis_kb.sources import build_connector

# "vocabulary" is the product's search vocabulary, which `aegis-kb load-pack` stores on every
# source of the product (decision G37) and query rewriting reads back.
_COMMON = {"redaction", "webhook_secret_ref", "allow_mass_delete", "vocabulary"}
_ALLOWED: dict[SourceKind, set[str]] = {
    SourceKind.FILESYSTEM: _COMMON
    | {
        "root",
        "include",
        "exclude",
        "default_doc_type",
        "doc_type_by_glob",
        "component_ids_by_glob",
        "max_file_bytes",
    },
    SourceKind.GIT: _COMMON
    | {"repo", "branch", "include", "exclude", "url_template", "component_ids_by_glob", "max_file_bytes"},
}
_MAX_CONFIG_BYTES = 16 * 1024
# The vocabulary has its own limits and isn't counted in _MAX_CONFIG_BYTES.
_MAX_VOCABULARY_BYTES = 64 * 1024
_MAX_TERMS = 500
_MAX_SYNONYMS = 20
_MAX_TERM_CHARS = 200
_MAX_PATTERNS = 20
_MAX_PATTERN_CHARS = 200
# nested quantifiers such as (a+)+ or (.*)* are the classic catastrophic-backtracking shapes
_NESTED_QUANTIFIER = re.compile(r"\((?:[^()\\]|\\.)*[+*](?:[^()\\]|\\.)*\)[+*{]")
_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")


def validate_source(source: Source, settings: Settings) -> None:
    cfg = source.config
    rest = {k: v for k, v in cfg.items() if k != "vocabulary"}
    if len(json.dumps(rest, default=str)) > _MAX_CONFIG_BYTES:
        raise ValidationFailed("source config is too large")
    allowed = _ALLOWED.get(source.kind, {"redaction", "webhook_secret_ref", "vocabulary"})
    unknown = sorted(set(cfg) - allowed)
    if unknown:
        raise ValidationFailed(f"unknown config keys for a {source.kind.value} source: {', '.join(unknown)}")
    for key in ("include", "exclude"):
        _string_list(cfg.get(key), key, 50, 200)
    if "webhook_secret_ref" in cfg and not _ENV_NAME.match(str(cfg["webhook_secret_ref"])):
        raise ValidationFailed(
            "webhook_secret_ref must be the NAME of an environment variable (e.g. KB_HOOK_SECRET_X)"
        )
    if "redaction" in cfg:
        _validate_redaction(cfg["redaction"])
    if "vocabulary" in cfg:
        _validate_vocabulary(cfg["vocabulary"])
    if source.kind in _ALLOWED:
        build_connector(
            source, settings.fs_allowed_roots
        )  # root/repo/branch/doc types are checked by the connector itself


def _string_list(value: Any, name: str, max_items: int, max_len: int) -> None:
    if value is None:
        return
    if (
        not isinstance(value, list)
        or len(value) > max_items
        or not all(isinstance(v, str) and 0 < len(v) <= max_len for v in value)
    ):
        raise ValidationFailed(
            f"{name} must be a list of at most {max_items} non-empty strings (max {max_len} characters)"
        )


def _validate_vocabulary(vocabulary: Any) -> None:
    """{term: [synonym, ...]}, as load-pack stores it from the pack's vocabulary.yaml."""
    if not isinstance(vocabulary, dict) or len(vocabulary) > _MAX_TERMS:
        raise ValidationFailed(f"vocabulary must be an object with at most {_MAX_TERMS} terms")
    if len(json.dumps(vocabulary)) > _MAX_VOCABULARY_BYTES:
        raise ValidationFailed("vocabulary is too large")
    for term, synonyms in vocabulary.items():
        if not isinstance(term, str) or not 0 < len(term) <= _MAX_TERM_CHARS:
            raise ValidationFailed(f"vocabulary term {term!r} must be 1-{_MAX_TERM_CHARS} characters")
        _string_list(synonyms, f"vocabulary[{term!r}]", _MAX_SYNONYMS, _MAX_TERM_CHARS)


def _validate_redaction(cfg: Any) -> None:
    if not isinstance(cfg, dict) or set(cfg) - {"masked_columns", "extra_patterns"}:
        raise ValidationFailed("redaction accepts only masked_columns and extra_patterns")
    _string_list(cfg.get("masked_columns"), "masked_columns", 200, 100)
    patterns = cfg.get("extra_patterns") or {}
    if not isinstance(patterns, dict) or len(patterns) > _MAX_PATTERNS:
        raise ValidationFailed(f"extra_patterns must be an object with at most {_MAX_PATTERNS} entries")
    for name, pattern in patterns.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,40}", name):
            raise ValidationFailed(f"invalid extra pattern name {name!r}")
        if not isinstance(pattern, str) or not 0 < len(pattern) <= _MAX_PATTERN_CHARS:
            raise ValidationFailed(
                f"pattern {name!r} must be a string of at most {_MAX_PATTERN_CHARS} characters"
            )
        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            raise ValidationFailed(f"pattern {name!r} is not a valid regular expression: {exc}") from exc
        if _NESTED_QUANTIFIER.search(pattern) or compiled.match(""):
            raise ValidationFailed(
                f"pattern {name!r} is rejected: nested quantifiers or an empty match are unsafe"
            )
