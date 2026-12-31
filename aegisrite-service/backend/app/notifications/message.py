"""What a notification says: the event, and its Teams card and email (plain text and HTML)."""

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from typing import Any
from urllib.parse import quote

from app.services.platform_rules import UNKNOWN_FAULTS


def fault_text(rule_id: str, entity: str) -> str:
    """The incident's fault, as "Known fault F01 on STG_O2C_ORDERS", or "Unknown fault on
    ritesync-loader" for one the platform's rules (U01, U02) raised: no catalog fault describes
    it."""
    if rule_id in UNKNOWN_FAULTS:
        return f"Unknown fault on {entity}"
    return f"Known fault {rule_id} on {entity}"


# Kinds of message, in the order a person meets them.
OPENED = "opened"
APPROVAL_REQUESTED = "approval_requested"
APPROVAL_ESCALATED = "approval_escalated"
APPROVAL_EXPIRED = "approval_expired"
CLOSED = "closed"
# Aegis v2 B4: Planning answered "code change needed"; the incident waits for people.
CODE_FIX_NEEDED = "code_fix_needed"
# Aegis v2 B6: Verify found the fix did not work (Aegis tries again, or gives up and people take
# over); a fix record waits for a person to approve it into the knowledge base.
VERIFY_FAILED = "verify_failed"
FIX_RECORD_PENDING = "fix_record_pending"
# Aegis v2 B7: Oversight's review of a decision came out serious.
OVERSIGHT_SERIOUS = "oversight_serious"
# Aegis v2 Phase 6: the SDLC Service's coding agent needs the approver's answer; its pull request
# is ready for a person to review; the code fix did not complete (it could not be sent, the
# service refused it, the work failed, or the pull request was closed without merging).
CODE_FIX_QUESTION = "code_fix_question"
CODE_FIX_REVIEW = "code_fix_review"
CODE_FIX_FAILED = "code_fix_failed"
# Aegis v2 UX: Pre QA found the environment at fault (a person fixes it and confirms in Aegis);
# Oversight's 7-day watch of the deployed fix closed with no recurrence (low priority), or the
# error came back (high priority).
ENVIRONMENT_ISSUE = "environment_issue"
WATCH_CLOSED = "watch_closed"
WATCH_REOPENED = "watch_reopened"
KINDS = (
    OPENED,
    APPROVAL_REQUESTED,
    APPROVAL_ESCALATED,
    APPROVAL_EXPIRED,
    CLOSED,
    CODE_FIX_NEEDED,
    VERIFY_FAILED,
    FIX_RECORD_PENDING,
    OVERSIGHT_SERIOUS,
    CODE_FIX_QUESTION,
    CODE_FIX_REVIEW,
    CODE_FIX_FAILED,
    ENVIRONMENT_ISSUE,
    WATCH_CLOSED,
    WATCH_REOPENED,
)

# The incident page's tab a message opens on (the link's `?tab=`), by kind. Kinds not listed open
# the incident page as it is.
TAB_OF_KIND = {
    CODE_FIX_QUESTION: "fix",
    CODE_FIX_REVIEW: "fix",
    CODE_FIX_FAILED: "fix",
    ENVIRONMENT_ISSUE: "fix",
    WATCH_CLOSED: "timeline",
    WATCH_REOPENED: "timeline",
}
# The button's and the email link's words, where "Open in Aegis" is not what the person does.
LINK_LABEL = {ENVIRONMENT_ISSUE: "Confirm resolved in Aegis"}
DEFAULT_LINK_LABEL = "Open in Aegis"

PRIORITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")
DEFAULT_MIN_PRIORITY = "HIGH"

# Teams' colours for the first line of the card, and the email's, by priority.
_TEAMS_COLOUR = {"CRITICAL": "Attention", "HIGH": "Attention", "MEDIUM": "Warning"}
_PRIORITY_COLOUR = {
    "CRITICAL": "#b42318",
    "HIGH": "#c4320a",
    "MEDIUM": "#b54708",
    "LOW": "#475467",
}
CARD_SCHEMA = "http://adaptivecards.io/schemas/adaptive-card.json"
CARD_TYPE = "application/vnd.microsoft.card.adaptive"


@dataclass(frozen=True)
class NoticeEvent:
    """One timeline event, with what a message about it needs from its incident."""

    event_id: str
    # None for a serious review of a decision that has no incident (a dismissal).
    incident_id: str | None
    kind: str
    product: str
    environment: str
    priority: str  # CRITICAL, HIGH, MEDIUM or LOW
    title: str
    entity: str
    rule_id: str
    summary: str
    occurred_at: datetime
    # For approvals: what is asked, one line per step ("A01: Restart the loader ...").
    asked: tuple[str, ...] = ()
    # For approvals that ended and incidents that closed: why, in a sentence.
    reason: str | None = None
    expires_at: str | None = None
    # For approvals: the approval's id (what an Approve or Reject link is about).
    approval_id: str | None = None
    # A System Map component that stopped answering: `entity` is then its display name.
    component_down: bool = False


# A button that does something: (its words, its link). Approve, Reject, Confirm resolved and
# Answer open a signed, single-use link (app.notifications.actlinks).
ActionLinks = Sequence[tuple[str, str]]


def priority_rank(priority: str) -> int:
    upper = priority.strip().upper()
    if upper not in PRIORITIES:
        upper = DEFAULT_MIN_PRIORITY
    return PRIORITIES.index(upper)


def allowed_priorities(min_priority: str | None) -> list[str]:
    """The priorities a box set to `min_priority` is told about: it and the more urgent ones."""
    return list(PRIORITIES[: priority_rank(min_priority or DEFAULT_MIN_PRIORITY) + 1])


def link_for(base_url: str, incident_id: str | None, kind: str | None = None) -> str | None:
    """The console's page of the incident (it uses hash routes), on the tab the kind of message
    is about; None without a base URL or an incident."""
    base = base_url.strip().rstrip("/")
    if not base or not incident_id:
        return None
    link = f"{base}/#/incident/{quote(incident_id, safe='')}"
    tab = TAB_OF_KIND.get(kind or "")
    return f"{link}?tab={tab}" if tab else link


def link_label(kind: str) -> str:
    return LINK_LABEL.get(kind, DEFAULT_LINK_LABEL)


def since_text(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _short_title(title: str, limit: int = 120) -> str:
    text = " ".join(title.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def headline(event: NoticeEvent) -> str:
    """The sentence that opens the card and the email."""
    what = {
        OPENED: "Incident opened",
        CLOSED: "Incident closed",
        APPROVAL_REQUESTED: "Approval needed",
        APPROVAL_ESCALATED: "Approval still waiting",
        APPROVAL_EXPIRED: "Approval expired",
        CODE_FIX_NEEDED: "Code change needed",
        VERIFY_FAILED: "The fix did not work",
        FIX_RECORD_PENDING: "Fix record waiting for approval",
        OVERSIGHT_SERIOUS: "Oversight flagged a serious problem",
        CODE_FIX_QUESTION: "The coding agent needs an answer",
        CODE_FIX_REVIEW: "PR ready for review",
        CODE_FIX_FAILED: "The code fix did not complete",
        ENVIRONMENT_ISSUE: "Environment issue found by Pre QA",
        WATCH_CLOSED: "Watch closed, the error did not come back",
        WATCH_REOPENED: "The error came back",
    }[event.kind]
    return f"{what}: {_short_title(event.title)}"


def subject(event: NoticeEvent) -> str:
    """The email subject, on one line. Incidents show their priority, approvals say Aegis."""
    tag = f"[{event.priority.upper()}]" if event.kind in (OPENED, CLOSED) else "[Aegis]"
    return " ".join(f"{tag} {headline(event)} ({event.environment})".split())


def _facts(event: NoticeEvent) -> list[tuple[str, str]]:
    facts = [
        ("Product", event.product),
        ("Environment", event.environment),
        ("Priority", event.priority.title()),
        ("Component", event.entity)
        if event.component_down
        else ("Fault", fault_text(event.rule_id, event.entity)),
        ("Since", since_text(event.occurred_at)),
    ]
    if event.kind == APPROVAL_REQUESTED and event.expires_at:
        facts.append(("Expires", event.expires_at))
    return facts


def _detail_lines(event: NoticeEvent) -> list[str]:
    lines = [event.summary] if event.summary else []
    if event.reason:
        lines.append(event.reason)
    return lines


def _envelope(card: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "message",
        "attachments": [{"contentType": CARD_TYPE, "contentUrl": None, "content": card}],
    }


def teams_payload(
    event: NoticeEvent, link: str | None, actions: ActionLinks = ()
) -> dict[str, Any]:
    """An Adaptive Card in the message envelope Teams' Workflows and webhooks accept."""
    title: dict[str, Any] = {
        "type": "TextBlock",
        "text": f"{event.priority.upper()} - {headline(event)}",
        "weight": "Bolder",
        "size": "Medium",
        "wrap": True,
    }
    if event.priority.upper() in _TEAMS_COLOUR:
        title["color"] = _TEAMS_COLOUR[event.priority.upper()]
    body: list[dict[str, Any]] = [
        title,
        {"type": "FactSet", "facts": [{"title": k, "value": v} for k, v in _facts(event)]},
    ]
    for line in _detail_lines(event):
        body.append({"type": "TextBlock", "text": line, "wrap": True})
    if event.asked:
        body.append({"type": "TextBlock", "text": "What is asked", "weight": "Bolder"})
        for step in event.asked:
            body.append({"type": "TextBlock", "text": f"- {step}", "wrap": True, "spacing": "None"})
    card: dict[str, Any] = {
        "type": "AdaptiveCard",
        "$schema": CARD_SCHEMA,
        "version": "1.4",
        "body": body,
    }
    buttons: list[dict[str, Any]] = [
        {"type": "Action.OpenUrl", "title": title, "url": url} for title, url in actions
    ]
    if link:
        buttons.append({"type": "Action.OpenUrl", "title": link_label(event.kind), "url": link})
    if buttons:
        card["actions"] = buttons
    return _envelope(card)


def connection_test_card() -> dict[str, Any]:
    """The card the Test button posts."""
    return _envelope(
        {
            "type": "AdaptiveCard",
            "$schema": CARD_SCHEMA,
            "version": "1.4",
            "body": [
                {
                    "type": "TextBlock",
                    "text": "Aegis connection test",
                    "weight": "Bolder",
                    "size": "Medium",
                },
                {
                    "type": "TextBlock",
                    "text": "This channel will receive Aegis incident and approval alerts.",
                    "wrap": True,
                },
            ],
        }
    )


def email_text(event: NoticeEvent, link: str | None, actions: ActionLinks = ()) -> str:
    lines = [headline(event), ""]
    lines += [f"{k}: {v}" for k, v in _facts(event)]
    detail = _detail_lines(event)
    if detail:
        lines += ["", *detail]
    if event.asked:
        lines += ["", "What is asked:", *[f"  - {step}" for step in event.asked]]
    if actions:
        lines += [""] + [f"{title}: {url}" for title, url in actions]
        lines += ["(Each link works once, for 30 minutes, and asks you to sign in to Aegis.)"]
    if link:
        lines += ["", f"{link_label(event.kind)}: {link}"]
    return "\n".join(lines) + "\n"


def email_html(event: NoticeEvent, link: str | None, actions: ActionLinks = ()) -> str:
    e = html.escape
    colour = _PRIORITY_COLOUR.get(event.priority.upper(), "#475467")
    rows = "".join(
        f'<tr><td style="padding:2px 12px 2px 0;color:#667085">{e(k)}</td><td>{e(v)}</td></tr>'
        for k, v in _facts(event)
    )
    parts = [
        '<div style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#101828">',
        f'<p style="margin:0 0 12px;font-size:16px;font-weight:600;color:{colour}">'
        f"{e(headline(event))}</p>",
        f'<table style="border-collapse:collapse">{rows}</table>',
    ]
    parts += [f'<p style="margin:12px 0 0">{e(line)}</p>' for line in _detail_lines(event)]
    if event.asked:
        items = "".join(f"<li>{e(step)}</li>" for step in event.asked)
        parts.append(
            f'<p style="margin:12px 0 4px;font-weight:600">What is asked</p><ul>{items}</ul>'
        )
    if actions:
        buttons = "".join(
            f'<a href="{e(url, quote=True)}" '
            'style="background:#175cd3;color:#ffffff;padding:8px 14px;border-radius:6px;'
            f'text-decoration:none;margin-right:8px">{e(title)}</a>'
            for title, url in actions
        )
        parts.append(
            f'<p style="margin:16px 0 0">{buttons}</p>'
            '<p style="margin:6px 0 0;color:#667085;font-size:12px">Each link works once, for '
            "30 minutes, and asks you to sign in to Aegis.</p>"
        )
    if link:
        parts.append(
            f'<p style="margin:16px 0 0"><a href="{e(link, quote=True)}" '
            'style="background:#175cd3;color:#ffffff;padding:8px 14px;border-radius:6px;'
            f'text-decoration:none">{e(link_label(event.kind))}</a></p>'
        )
    parts.append("</div>")
    return "".join(parts)


def build_email(
    event: NoticeEvent,
    link: str | None,
    *,
    sender: str,
    recipients: list[str],
    actions: ActionLinks = (),
) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = subject(event)
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message.set_content(email_text(event, link, actions))
    message.add_alternative(email_html(event, link, actions), subtype="html")
    return message


def build_test_email(*, sender: str, recipients: list[str]) -> EmailMessage:
    message = EmailMessage()
    message["Subject"] = "[Aegis] Connection test"
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message.set_content("Aegis connection test: this address will receive Aegis alerts.\n")
    return message


ADDRESS = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+$")


def valid_recipients(raw: Any) -> list[str]:
    """The usable addresses of a box's To list (a list, or a comma-separated string)."""
    items = raw if isinstance(raw, list) else str(raw or "").split(",")
    return [a for a in (str(item).strip() for item in items) if ADDRESS.match(a)]
