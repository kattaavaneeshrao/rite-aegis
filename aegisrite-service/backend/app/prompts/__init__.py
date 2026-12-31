"""Every prompt Aegis sends to a model, one file each, kept out of the code that uses them.

    from app.prompts import render
    render("detect/system", product="RITESYNC", threshold=0.75)

A prompt is `app/prompts/<name>.md`. Placeholders are `${name}` (string.Template), so JSON braces
in a prompt need no escaping, and a missing value raises instead of sending a broken prompt.
"""

from functools import lru_cache
from pathlib import Path
from string import Template

PROMPTS_DIR = Path(__file__).resolve().parent


class PromptError(KeyError):
    """A prompt file is missing, or a placeholder in it got no value."""


@lru_cache(maxsize=64)
def _template(name: str) -> Template:
    path = PROMPTS_DIR / f"{name}.md"
    if not path.is_file():
        raise PromptError(f"no prompt file {path}")
    return Template(path.read_text(encoding="utf-8").strip())


def render(name: str, **values: object) -> str:
    try:
        return _template(name).substitute({k: str(v) for k, v in values.items()})
    except KeyError as exc:
        raise PromptError(f"prompt {name} needs a value for {exc}") from exc


def placeholders(name: str) -> set[str]:
    """The placeholders a prompt expects, for tests that check every prompt renders."""
    return set(_template(name).get_identifiers())


def names() -> list[str]:
    """Every prompt file, as the name render() takes."""
    return sorted(
        path.relative_to(PROMPTS_DIR).with_suffix("").as_posix()
        for path in PROMPTS_DIR.rglob("*.md")
    )
