"""Versioned prompt files of the Coder (`aegis_sdlc/prompts/coder/`). A prompt is never edited in place: a change
is a new `vN` file."""

from __future__ import annotations

import hashlib
from importlib import resources
from string import Template

PROMPT_VERSION = "coder.v3"
_SYSTEM = "coder.system.v3.md"
_TASK = "coder.task.v3.md"


def _read(name: str) -> str:
    return (resources.files("aegis_sdlc.prompts") / "coder" / name).read_text(encoding="utf-8")


def system_prompt() -> str:
    """The fixed instructions and the block format (the loop adds the tool protocol)."""
    return _read(_SYSTEM)


def task_prompt(**values: str) -> str:
    """The trusted statement of this run's job; values are service-set (round, repository, allowed paths)."""
    return Template(_read(_TASK)).safe_substitute(values)


def prompt_digest() -> str:
    """A short hash of both files, written to the step log so a run names the exact prompt text."""
    return hashlib.sha256((system_prompt() + _read(_TASK)).encode()).hexdigest()[:16]
