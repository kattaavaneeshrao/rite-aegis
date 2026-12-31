"""The documentation must not fall behind the code."""

from __future__ import annotations

import re
from pathlib import Path

from aegis_kb import providers
from aegis_kb.config import Settings

REPO = Path(__file__).resolve().parents[4]
REFERENCE = (REPO / "docs" / "guides" / "configuration-reference.md").read_text(encoding="utf-8")
README = (REPO / "services" / "kb" / "README.md").read_text(encoding="utf-8")


def test_every_setting_is_in_the_configuration_reference() -> None:
    """Adding a setting without documenting it fails here."""
    documented = set(re.findall(r"`([a-z][a-z0-9_]*)`", REFERENCE))
    missing = sorted(name for name in Settings.model_fields if name not in documented)
    assert not missing, f"document these settings in docs/guides/configuration-reference.md: {missing}"


def test_the_reference_names_no_setting_that_does_not_exist() -> None:
    rows = re.findall(r"^\| `([a-z][a-z0-9_]*)`(?:, `([a-z][a-z0-9_]*)`)? \|", REFERENCE, flags=re.M)
    named = {n for row in rows for n in row if n}
    unknown = sorted(n for n in named if n not in Settings.model_fields)
    assert not unknown, f"the reference documents settings that no longer exist: {unknown}"


def test_every_provider_is_named_in_the_provider_guide_and_the_readme() -> None:
    guide = (REPO / "docs" / "guides" / "choosing-providers.md").read_text(encoding="utf-8")
    for kind in providers.KINDS:
        for p in providers.providers(kind):
            if p.dev_only or not p.builtin:
                continue
            assert f"`{p.name}`" in guide, f"{kind} {p.name} is not in docs/guides/choosing-providers.md"
            assert p.name in README, f"{kind} {p.name} is not in the service README"


def test_the_readme_links_point_at_files_that_exist() -> None:
    for target in re.findall(r"\]\((?!https?://|#)([^)#]+)", README):
        assert (REPO / "services" / "kb" / target).resolve().exists(), (
            f"README links to a missing file: {target}"
        )
