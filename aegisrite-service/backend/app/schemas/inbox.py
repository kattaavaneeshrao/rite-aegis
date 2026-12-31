"""What is waiting on the signed-in person (GET /me/inbox)."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

InboxKind = Literal[
    "approval",
    "code_fix_approval",
    "question",
    "environment_issue",
    "pr_review",
    "came_back",
    "assigned",
]
INBOX_KINDS: tuple[InboxKind, ...] = (
    "approval",
    "code_fix_approval",
    "question",
    "environment_issue",
    "pr_review",
    "came_back",
    "assigned",
)


class InboxAction(BaseModel):
    """The one thing to do about an item. `navigate` goes to a console route, `external` opens a
    link (a GitHub pull request), `api` is a call the console makes after asking the person to
    confirm (`confirm` is the question to ask)."""

    label: str
    type: Literal["navigate", "external", "api"]
    target: str
    method: Literal["GET", "POST"] | None = None
    body: dict[str, str] | None = None
    confirm: str | None = None


class InboxItem(BaseModel):
    id: str
    kind: InboxKind
    incident_id: str
    incident_key: str
    incident_title: str
    product: str
    environment: str
    priority: str
    since: datetime
    age_seconds: int
    detail: str
    action: InboxAction


class InboxRead(BaseModel):
    total: int
    counts: dict[str, int]
    items: list[InboxItem]
