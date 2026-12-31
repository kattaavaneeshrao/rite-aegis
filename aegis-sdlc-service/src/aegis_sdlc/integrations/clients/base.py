"""What intake needs from a client product, independent of which product it is."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from aegis_sdlc.models.tables import WorkItem


class ClientUnavailable(Exception):
    """The client could not give a definite answer (network error, timeout, 5xx, unusable reply).

    Intake retries; it never treats this as "not recorded".
    """


@dataclass(frozen=True)
class ApprovalCheck:
    """The client's answer about an approval.

    Attributes:
        recorded: True only if the client confirms a matching approval.
        detail: Short reason, sent to the client when `recorded` is False.
        mismatch: True when the approval exists but was given for another change than the work item asks for.
    """

    recorded: bool
    detail: str
    mismatch: bool = False


class ClientAdapter(Protocol):
    """One implementation per client product."""

    async def approval_recorded(self, item: WorkItem) -> ApprovalCheck:
        """Ask the client whether the item's approval is on its record.

        Raises:
            ClientUnavailable: If no definite answer could be had.
        """
        ...
