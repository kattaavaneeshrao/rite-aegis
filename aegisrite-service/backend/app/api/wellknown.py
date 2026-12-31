"""Aegis's public key set, which products use to verify action tokens (TRD 16.4)."""

import logging
from typing import Annotated, Any

from fastapi import APIRouter, Depends

from app.executor.signing import Signer, SigningUnavailableError, load_signer

logger = logging.getLogger(__name__)

router = APIRouter(tags=["well-known"])


def get_signer() -> Signer | None:
    """The configured signer, or None when there is no key yet; tests replace it."""
    try:
        return load_signer()
    except SigningUnavailableError as exc:
        logger.warning("No action-signing key to publish: %s", exc)
        return None


@router.get("/.well-known/jwks.json")
async def jwks(signer: Annotated[Signer | None, Depends(get_signer)]) -> dict[str, Any]:
    """Public. Empty until a signing key exists, so products refuse every token until then."""
    return {"keys": [signer.public_jwk()] if signer is not None else []}
