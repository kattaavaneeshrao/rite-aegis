"""Versioned prompt files: the text, its version and a content hash for the step log.

One folder per agent (`<agent>/<agent>.vN.md`); the data-handling preamble every role file starts with is
`shared/preamble.vN.md`. The Coder's two files are read by `aegis_sdlc.agents.coder.prompts`.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

_DIR = Path(__file__).parent
_NAME = re.compile(r"[a-z_]+")
_VERSION = re.compile(r"v\d+")


@dataclass(frozen=True)
class Prompt:
    """A prompt file: `text` is the preamble followed by the role contract."""

    name: str
    version: str
    text: str
    sha256: str

    @property
    def label(self) -> str:
        """`planner.v1`, as recorded in the step log."""
        return f"{self.name}.{self.version}"


def load_prompt(name: str, version: str = "v1", *, preamble: str | None = None) -> Prompt:
    """Load `prompts/<name>/<name>.<version>.md` with a data-handling preamble in front.

    The preamble is `shared/preamble.<preamble>.md`; by default it is the version of the role file. A role file that keeps
    the preamble it was written against names that version, so a new role version need not copy the preamble.

    Raises:
        ValueError: The name or a version is not a plain identifier.
        FileNotFoundError: No such prompt file.
    """
    preamble_version = preamble or version
    if (
        not _NAME.fullmatch(name)
        or not _VERSION.fullmatch(version)
        or not _VERSION.fullmatch(preamble_version)
    ):
        raise ValueError("bad prompt name or version")
    preamble_text = (_DIR / "shared" / f"preamble.{preamble_version}.md").read_text(encoding="utf-8")
    role = (_DIR / name / f"{name}.{version}.md").read_text(encoding="utf-8")
    text = f"{preamble_text.rstrip()}\n\n{role.rstrip()}\n"
    return Prompt(name, version, text, hashlib.sha256(text.encode()).hexdigest())
