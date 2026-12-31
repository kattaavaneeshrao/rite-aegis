"""What the narrative workflows are started with (stories C-07, C-08). Plain dataclasses, so Core
can carry them."""

from dataclasses import dataclass


@dataclass(frozen=True)
class CommentaryRequest:
    # None: every environment with anything going on.
    product: str | None = None
    environment: str | None = None
    # Someone asked: write one even when nothing has changed since the last.
    force: bool = False


@dataclass(frozen=True)
class ReportRequest:
    # None: every environment with anything going on in the shift.
    product: str | None = None
    environment: str | None = None
    period_hours: int = 8
    # Who asked; None for the schedule.
    requested_by: str | None = None
