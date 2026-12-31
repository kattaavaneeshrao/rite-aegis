"""Chooses the adapter for a client id."""

from __future__ import annotations

from aegis_sdlc.core.config import Settings
from aegis_sdlc.integrations.clients.aegis import AegisAdapter
from aegis_sdlc.integrations.clients.base import ApprovalCheck, ClientAdapter, ClientUnavailable
from aegis_sdlc.models.tables import WorkItem
from aegis_sdlc.security.keys import Signer


class _MissingAdapter:
    """Stands in for a client without an adapter: its approvals can never be verified."""

    def __init__(self, client_id: str) -> None:
        self._client_id = client_id

    async def approval_recorded(self, item: WorkItem) -> ApprovalCheck:
        raise ClientUnavailable(f"no adapter for client {self._client_id!r}")


# The clients whose approvals are asked of Aegis: Aegis itself, and the Public API gateway (v5 flow), which is the
# service's single registered client and forwards the approval check on to Aegis (`SDLC_AEGIS_BASE_URL` is the gateway).
AEGIS_CLIENT_IDS = frozenset({"aegis", "public-api"})


def adapter_for(client_id: str, settings: Settings, signer: Signer) -> ClientAdapter:
    """Return the adapter for a client. Only Aegis (directly or through the Public API) exists in version 1.

    A client without an adapter gets one that always reports `ClientUnavailable`, so its work
    items end as `approval_unverifiable` instead of being accepted unchecked.
    """
    if client_id in AEGIS_CLIENT_IDS:
        return AegisAdapter(
            base_url=settings.aegis_base_url,
            signer=signer,
            service_id=settings.service_id,
            audience=settings.aegis_audience,
        )
    return _MissingAdapter(client_id)
