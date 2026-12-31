"""Secret settings of System Map components, encrypted at rest (design section 4).

Fernet (AES-128-CBC with HMAC-SHA256) with the key in INTEGRATION_KEYS_FILE, which lives in
.env's world, not the database's: a copy of the database alone doesn't reveal a secret. The API
never returns a secret, only that it is set and its last four characters.

Make a key once per installation:

    python -m app.integrations.secrets new-key > .secrets/integrations.key

Losing the key means every secret on every map has to be entered again.
"""

import sys
from functools import lru_cache
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings


class SecretsUnavailableError(RuntimeError):
    """The key file is missing or not a key: secrets can't be stored or read."""


class SecretBox:
    def __init__(self, key: bytes) -> None:
        try:
            self._fernet = Fernet(key)
        except (ValueError, TypeError) as exc:
            raise SecretsUnavailableError(
                "INTEGRATION_KEYS_FILE doesn't hold a Fernet key"
            ) from exc

    @classmethod
    def from_file(cls, path: str) -> "SecretBox":
        try:
            return cls(Path(path).read_bytes().strip())
        except OSError as exc:
            raise SecretsUnavailableError(f"INTEGRATION_KEYS_FILE can't be read ({path})") from exc

    def seal(self, value: str) -> str:
        return self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def open(self, sealed: str) -> str:
        try:
            return self._fernet.decrypt(sealed.encode("ascii")).decode("utf-8")
        except InvalidToken as exc:
            raise SecretsUnavailableError(
                "A secret can't be decrypted with INTEGRATION_KEYS_FILE"
            ) from exc


def hint(value: str) -> str:
    """What the console shows of a secret: its last four characters, or less for a short one."""
    return value[-4:] if len(value) >= 12 else value[-1:] if len(value) >= 4 else ""


@lru_cache(maxsize=1)
def secret_box() -> SecretBox:
    return SecretBox.from_file(settings.integration_keys_file)


if __name__ == "__main__":  # pragma: no cover - a one-off command
    if sys.argv[1:] != ["new-key"]:
        sys.exit("usage: python -m app.integrations.secrets new-key")
    sys.stdout.write(Fernet.generate_key().decode("ascii") + "\n")
