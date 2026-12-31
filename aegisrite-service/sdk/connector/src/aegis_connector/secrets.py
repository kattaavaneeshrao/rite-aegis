"""Secret resolution.

An instance file never holds a secret, only a *reference* such as ``env://RITESYNC_LOKI_TOKEN``. The
runner turns references into values at start-up, in memory, and hands them to ``configure``. Values are
never logged, never put in events and never written back to disk.

Supported now: ``env://NAME`` (an environment variable) and ``file://PATH`` (a file's contents, which is
how Kubernetes mounts secrets). A vault reference (``vault://...``) plugs in by adding a resolver for the
``vault`` scheme; nothing else changes.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol

from aegis_connector.errors import ConfigError
from aegis_connector.manifest import Manifest

_REFERENCE = re.compile(r"^(?P<scheme>[a-z][a-z0-9+.-]*)://(?P<rest>.+)$")


class SecretResolver(Protocol):
    def resolve(self, reference: str) -> str:
        """Return the secret a reference points to, or raise ``ConfigError``."""


def split_reference(reference: str) -> tuple[str, str]:
    """``'env://X'`` becomes ``('env', 'X')``. Raises ``ConfigError`` if it is not a reference."""
    match = _REFERENCE.match(reference)
    if match is None:
        raise ConfigError(
            "a secret must be given as a reference such as env://NAME, never as the secret itself",
            hint="put the value in an environment variable or a mounted file and reference it",
        )
    return match.group("scheme"), match.group("rest")


class EnvSecretResolver:
    """``env://NAME``"""

    def resolve(self, reference: str) -> str:
        _, name = split_reference(reference)
        value = os.environ.get(name)
        if value is None or value == "":
            raise ConfigError(
                f"environment variable {name} is not set or is empty",
                hint=f"set {name} where this connector runs",
            )
        return value


class FileSecretResolver:
    """``file://PATH``; the file's contents with surrounding whitespace removed."""

    def resolve(self, reference: str) -> str:
        _, location = split_reference(reference)
        path = Path(location)
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError as error:
            raise ConfigError(
                f"cannot read the secret file {path}: {error.strerror or type(error).__name__}",
                hint="check the path and that the connector's user may read it",
            ) from error
        if not value:
            raise ConfigError(f"the secret file {path} is empty")
        return value


class SchemeSecretResolver:
    """Dispatches a reference to the resolver registered for its scheme."""

    def __init__(self, resolvers: Mapping[str, SecretResolver] | None = None) -> None:
        self._resolvers: dict[str, SecretResolver] = dict(
            resolvers if resolvers is not None else {"env": EnvSecretResolver(), "file": FileSecretResolver()}
        )

    def resolve(self, reference: str) -> str:
        scheme, _ = split_reference(reference)
        resolver = self._resolvers.get(scheme)
        if resolver is None:
            known = ", ".join(f"{name}://" for name in sorted(self._resolvers))
            raise ConfigError(f"unsupported secret scheme '{scheme}://'", hint=f"use one of: {known}")
        return resolver.resolve(reference)


def resolve_secrets(
    manifest: Manifest, references: Mapping[str, str], resolver: SecretResolver
) -> dict[str, str]:
    """Resolve the references an instance gave for the secret slots its connector declares."""
    slots = {slot.name: slot for slot in manifest.secrets}
    unknown = sorted(set(references) - set(slots))
    if unknown:
        known = ", ".join(sorted(slots)) or "none"
        raise ConfigError(
            f"the connector '{manifest.id}' has no secret slot named {', '.join(unknown)}",
            hint=f"its slots are: {known}",
        )
    resolved: dict[str, str] = {}
    for name, slot in slots.items():
        reference = references.get(name)
        if reference is None:
            if slot.required:
                raise ConfigError(
                    f"the secret '{name}' is required but the instance does not give one",
                    hint=f"add secrets.{name}: env://SOME_VARIABLE to the instance",
                )
            continue
        try:
            resolved[name] = resolver.resolve(reference)
        except ConfigError as error:
            raise ConfigError(f"secret '{name}': {error.message}", hint=error.hint) from error
    return resolved
