"""The security checks (story S-01), as plain functions of what Aegis read: each says what it
found as an `Observation`, which the sweep turns into a finding or updates one.

- secrets_in_logs: lines the connector masked a secret or personal data in. The line Aegis keeps
  is masked, but the application wrote it in clear, so its log store holds it in clear.
- sign_in_failures: many failed sign-ins from one component within one check.
- database_can_write: a database box's read-only user that could in fact change data.
- risky_settings: map settings that send or read data unprotected: logs read without
  authentication, a message bus or mail without encryption, plain http addresses.
"""

import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from urllib.parse import urlsplit

SECRETS_IN_LOGS = "secrets_in_logs"
SIGN_IN_FAILURES = "sign_in_failures"
DATABASE_CAN_WRITE = "database_can_write"
RISKY_SETTINGS = "risky_settings"
# The Audit agent's hourly check of the audit ledger (app.oversight), shown with these.
AUDIT_CHAIN = "audit_chain"
# Oversight's serious reviews (Aegis v2 B7): one finding per review. Not a check with a coverage
# row (it runs on decisions, not on an environment's logs), so it is not in DETECTIONS.
OVERSIGHT_REVIEW = "oversight_review"

# Every check, as the Coverage tab names and explains it.
DETECTIONS: dict[str, tuple[str, str]] = {
    SECRETS_IN_LOGS: (
        "Secrets in logs",
        "Passwords, tokens, keys or personal data the masker caught in the environment's lines",
    ),
    SIGN_IN_FAILURES: (
        "Failed sign-ins",
        "Many failed sign-ins from one component within one check",
    ),
    DATABASE_CAN_WRITE: (
        "Database accounts that can write",
        "Each database box's read-only user, checked against the database's catalogue",
    ),
    RISKY_SETTINGS: (
        "Risky map settings",
        "Logs read without authentication, a bus or mail without encryption, plain http",
    ),
    AUDIT_CHAIN: (
        "Audit ledger chain",
        "The Audit agent's hourly check that each audit block follows the last, untouched",
    ),
}
SEVERITY_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}

# The masker's tokens (aegis_redaction): [REDACTED:<kind>].
TOKEN = re.compile(r"\[REDACTED:([A-Z_]+)\]")
CRITICAL_KINDS = frozenset({"PRIVATE_KEY"})
CREDENTIAL_KINDS = frozenset(
    {"SECRET", "TOKEN", "JWT", "KEY", "API_KEY", "CREDENTIALS", "COOKIE", "SESSION"}
)
# Contact details, addresses and user names are masked too, but are ordinary in logs.
ORDINARY_KINDS = frozenset({"EMAIL", "PHONE", "IP", "USER"})

SIGN_IN_FAILURE = re.compile(
    r"(?i)\b(authentication failed|log-?in failed|sign-?in failed|logon failed"
    r"|invalid (?:user ?name|username|password|credentials)|bad credentials|wrong password"
    r"|access denied for user|password authentication failed|account (?:is )?locked"
    r"|ORA-01017|ORA-28000|401 unauthori[sz]ed)"
)
MAX_EXAMPLES = 2
URL_FIELDS = {"url": "address", "health_url": "health URL", "status_url": "status URL"}


class Line(Protocol):
    """A kept signal line (app.models.signal_state.SignalLine), already masked."""

    @property
    def component(self) -> str: ...
    @property
    def time(self) -> datetime: ...
    @property
    def text(self) -> str: ...


@dataclass(frozen=True)
class Observation:
    detection: str
    subject: str
    severity: str
    title: str
    verdict: str
    facts: list[str] = field(default_factory=list)
    # Lines, failures, or 1 for a check that found it again.
    occurrences: int = 1


def _when(lines: Sequence[Line]) -> str:
    first, last = min(x.time for x in lines), max(x.time for x in lines)
    if first == last:
        return f"At {first:%d %b %H:%M} UTC"
    return f"From {first:%d %b %H:%M} to {last:%d %b %H:%M} UTC"


def _examples(lines: Sequence[Line]) -> list[str]:
    return [f"Example (masked): {x.text[:240]}" for x in lines[:MAX_EXAMPLES]]


def secrets_in_logs(lines: Iterable[Line]) -> list[Observation]:
    by_component: dict[str, list[Line]] = {}
    kinds: dict[str, Counter[str]] = {}
    for line in lines:
        found = [k for k in TOKEN.findall(line.text) if k not in ORDINARY_KINDS]
        if found:
            by_component.setdefault(line.component, []).append(line)
            kinds.setdefault(line.component, Counter()).update(found)
    observed: list[Observation] = []
    for component, its_lines in sorted(by_component.items()):
        counted = kinds[component]
        if CRITICAL_KINDS & counted.keys():
            severity, what = "critical", "a private key"
        elif CREDENTIAL_KINDS & counted.keys():
            severity, what = "high", "passwords, tokens or keys"
        else:
            severity, what = "medium", "personal or protected data"
        observed.append(
            Observation(
                SECRETS_IN_LOGS,
                component,
                severity,
                f"{component} writes {what} to its logs",
                "Aegis masked them before keeping or sending any line, but the application wrote "
                "them in clear: anyone who can read these logs where they are stored can see them.",
                [
                    f"{len(its_lines)} line{'s' if len(its_lines) > 1 else ''} carried {what}",
                    "Kinds: " + ", ".join(f"{k} x{n}" for k, n in sorted(counted.items())),
                    _when(its_lines),
                    *_examples(its_lines),
                ],
                len(its_lines),
            )
        )
    return observed


def sign_in_failures(lines: Iterable[Line], threshold: int) -> list[Observation]:
    by_component: dict[str, list[Line]] = {}
    for line in lines:
        if SIGN_IN_FAILURE.search(line.text):
            by_component.setdefault(line.component, []).append(line)
    observed: list[Observation] = []
    for component, its_lines in sorted(by_component.items()):
        if len(its_lines) < threshold:
            continue
        observed.append(
            Observation(
                SIGN_IN_FAILURES,
                component,
                "high" if len(its_lines) >= 5 * threshold else "medium",
                f"Repeated failed sign-ins in {component}",
                f"{len(its_lines)} sign-ins failed within one check (the limit is {threshold}). "
                "It can be a wrong password left in a job's settings, or someone trying passwords.",
                [f"{len(its_lines)} failed sign-ins", _when(its_lines), *_examples(its_lines)],
                len(its_lines),
            )
        )
    return observed


def database_can_write(box: str, engine: str, user: str, writes: Sequence[str]) -> Observation:
    return Observation(
        DATABASE_CAN_WRITE,
        box,
        "high",
        f"{box}'s read-only account can change data",
        f"Aegis signs in to {box} as {user} to read only, but the account {', '.join(writes)}. "
        "If Aegis's copy of its password leaked, it could be used to change data.",
        [
            f"{engine}, signed in as {user}",
            *(f"It {w}" for w in writes),
            "Checked from the database's catalogue; nothing was written",
        ],
    )


def _plain(url: str) -> str:
    """An address as a fact shows it: scheme, host, port and path, never credentials or a query."""
    parts = urlsplit(url)
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{parts.hostname or ''}{port}{parts.path or ''}"


def risky_settings(components: Iterable[Mapping[str, Any]]) -> list[Observation]:
    """From a saved map's components (its body; no secrets in it)."""
    observed: list[Observation] = []
    for c in components:
        name, kind, values = str(c.get("name")), str(c.get("type")), c.get("values") or {}
        if kind == "loki" and values.get("auth") == "None":
            observed.append(
                Observation(
                    RISKY_SETTINGS,
                    name,
                    "medium",
                    f"{name} is read without authentication",
                    "Aegis reads these logs with no token or password, so anyone who can reach the "
                    "log store can read the same lines, in clear.",
                    [f"Authentication: None, at {_plain(str(values.get('url', '')))}"],
                )
            )
        if kind == "bus" and values.get("security") == "Plaintext":
            observed.append(
                Observation(
                    RISKY_SETTINGS,
                    name,
                    "medium",
                    f"{name} is watched without encryption",
                    "The message bus is reached without TLS or authentication: its messages can be "
                    "read, or sent, by anyone on the network path.",
                    [
                        "Security: Plaintext",
                        f"Brokers: {', '.join(map(str, values.get('brokers') or []))}",
                    ],
                )
            )
        if kind == "email" and values.get("security") == "None":
            observed.append(
                Observation(
                    RISKY_SETTINGS,
                    name,
                    "medium",
                    f"{name} sends alerts without encryption",
                    "Mail goes to the server with neither TLS nor STARTTLS: alerts, and the mail "
                    "account's password, cross the network in clear.",
                    ["Security: None"],
                )
            )
        plain = [
            f"Its {label} is {_plain(str(values[key]))}"
            for key, label in URL_FIELDS.items()
            if str(values.get(key) or "").lower().startswith("http://")
        ]
        if plain:
            observed.append(
                Observation(
                    RISKY_SETTINGS,
                    f"{name} (plain http)",
                    "low",
                    f"{name} is reached over plain http",
                    "What passes over plain http can be read or changed on the way. Aegis "
                    "allows it only for hosts an Admin allows under Governance, Plain-http hosts.",
                    plain,
                )
            )
    return observed
