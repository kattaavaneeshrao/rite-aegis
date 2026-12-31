"""The image allow-list: callers name an image by key, never by reference."""

from __future__ import annotations

import re
from collections.abc import Mapping

from aegis_sdlc.core.errors import AppError
from aegis_sdlc.core.json_types import JsonValue

WORKSPACE_KEY = "workspace"
"""The key of the image that holds the clone; it is never offered to callers as a run image."""

_KEY = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_REF = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}")
_DIGEST = re.compile(r"@sha256:[0-9a-f]{64}")


def _check_pinned(ref: str) -> None:
    if not _REF.fullmatch(ref):
        raise ValueError(f"{ref!r} is not an image reference")
    if _DIGEST.search(ref):
        return
    tag = ref.rsplit("/", 1)[-1].partition(":")[2]
    if not tag or tag == "latest":
        raise ValueError(f"image {ref!r} must be pinned by a tag other than latest, or by digest")


def validate_images(images: Mapping[str, str]) -> dict[str, str]:
    """Check the key-to-reference map from `SDLC_SANDBOX_IMAGES`.

    Raises:
        ValueError: A key is malformed, a reference is not pinned, or `workspace` is missing.
    """
    for key, ref in images.items():
        if not _KEY.fullmatch(key):
            raise ValueError(f"image key {key!r} must match {_KEY.pattern}")
        _check_pinned(ref)
    if WORKSPACE_KEY not in images:
        raise ValueError(f"the image map needs a {WORKSPACE_KEY!r} entry")
    return dict(images)


def run_image(images: Mapping[str, str], key: str) -> str:
    """Return the pinned reference for a run image key.

    Raises:
        AppError: 422 `unknown_image` when the key is not in the allow-list.
    """
    if key == WORKSPACE_KEY or key not in images:
        allowed: list[JsonValue] = [k for k in sorted(images) if k != WORKSPACE_KEY]
        raise AppError(
            status_code=422,
            code="unknown_image",
            message="The image key is not in the allow-list",
            details={"allowed": allowed},
        )
    return images[key]
