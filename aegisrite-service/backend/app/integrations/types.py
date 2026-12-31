"""The component types an Admin can place on a System Map, and the settings each one needs.

Types live in code because each needs code behind it (a connector, a test, a client); Admins
can't invent one the backend can't use. Components are data: an environment's map holds
components of these types with their settings. Secret settings are never part of a component's
values; they are stored encrypted beside it (app.integrations.secrets).
"""

from dataclasses import asdict, dataclass
from typing import Any, Literal

from app.integrations.addresses import origin_of
from app.integrations.deep_checks import KAFKA_SECURITY

FieldKind = Literal["text", "url", "secret", "select", "number", "toggle", "list"]
Group = Literal["needed", "integration", "monitored"]
# What a type gives Aegis, for the readiness checklist beside each map.
# The AI models are set up per agent in the console, not on a map (story M-05).
# The knowledge base is Aegis's own, set up in .env, so it isn't something a map must give.
Need = Literal["log", "actions", "notify"]

AEGIS = "aegis"


@dataclass(frozen=True)
class FieldSpec:
    key: str
    label: str
    kind: FieldKind = "text"
    required: bool = False
    default: str | None = None
    options: tuple[str, ...] = ()
    placeholder: str | None = None
    # Shown, and checked, only when another field has this value: (field, value).
    when: tuple[str, str] | None = None
    max_length: int = 500
    # The least a number may be (probes and polls can't hammer what they watch).
    minimum: float | None = None


@dataclass(frozen=True)
class ComponentType:
    key: str
    name: str
    group: Group | None
    shape: Literal["hub", "system", "external"]
    description: str
    fields: tuple[FieldSpec, ...]
    need: Need | None = None
    # Has a Test connection. With `connect`, only once one of those fields is filled (a
    # monitored system without an address is just a box on the map).
    testable: bool = False
    connect: tuple[str, ...] = ()
    singleton: bool = False

    def spec(self, key: str) -> FieldSpec | None:
        return next((f for f in self.fields if f.key == key), None)

    def secret_fields(self) -> tuple[FieldSpec, ...]:
        return tuple(f for f in self.fields if f.kind == "secret")

    def public(self) -> dict[str, Any]:
        """What the console needs to draw the palette and the inspector."""
        return asdict(self)


# Settings that say where a component's connection (and so its secrets) goes. Grafana's Explore
# link is only shown to people, never called with a secret.
_ADDRESS_KEYS = ("host", "port", "brokers")


def destination(component_type: ComponentType, values: dict[str, Any]) -> dict[str, str]:
    """Where a component's secrets would be sent: each address setting, as its origin. Secrets
    saved for one destination must not be used for another (see integrations.maps)."""
    found: dict[str, str] = {}
    for spec in component_type.fields:
        raw = values.get(spec.key, spec.default)
        text = ",".join(raw) if isinstance(raw, list) else str(raw or "")
        if spec.kind == "url" and spec.key != "grafana_url":
            found[spec.key] = origin_of(text) or text.strip().lower()
        elif spec.key in _ADDRESS_KEYS:
            found[spec.key] = text.strip().lower()
    return found


def _f(key: str, label: str, kind: FieldKind = "text", **extra: Any) -> FieldSpec:
    return FieldSpec(key=key, label=label, kind=kind, **extra)


RULES = _f("rules", "Fault rules about it", "list", placeholder="F19, F20")
LOG_NAMES = _f("components", "Log component names", "list", placeholder="my-app-api")
# How often Aegis asks a monitored component's address whether it answers (story M-07).
PROBE_SECONDS = _f("probe_seconds", "Probe every (seconds)", "number", default="60", minimum=15)
# Who an incident on this box goes to when no known fault explains it (story M-08).
OWNER = _f("owner", "Owner (team or person)", placeholder="Platform team")
OWNER_CONTACT = _f(
    "owner_contact", "Owner's contact (email or group)", placeholder="platform-team@example.com"
)

TYPES: dict[str, ComponentType] = {
    t.key: t
    for t in (
        ComponentType(
            "loki",
            "Loki",
            "needed",
            "external",
            "Where this environment's logs are read from",
            need="log",
            testable=True,
            # The signals service reads one Loki per environment (story M-04).
            singleton=True,
            fields=(
                _f(
                    "url",
                    "Base URL",
                    "url",
                    required=True,
                    placeholder="https://loki.example.com:3100",
                ),
                _f("selector", "Stream selector", required=True, placeholder='{job="my-app"}'),
                _f(
                    "auth",
                    "Authentication",
                    "select",
                    required=True,
                    options=("None", "Bearer token", "Basic"),
                ),
                _f("tenant", "Tenant (X-Scope-OrgID)"),
                _f("token", "Bearer token", "secret", required=True, when=("auth", "Bearer token")),
                _f("username", "Username", required=True, when=("auth", "Basic")),
                _f("password", "Password", "secret", required=True, when=("auth", "Basic")),
                _f(
                    "poll_seconds",
                    "Read every (seconds)",
                    "number",
                    required=True,
                    default="5",
                    minimum=1,
                ),
                _f("grafana_url", "Grafana Explore link", "url"),
            ),
        ),
        # Aegis's own knowledge base: an internal service set up in .env (decided 18 Oct), so it
        # has no settings here. It can be drawn on the map, where it shows its health.
        ComponentType(
            "kb",
            "Knowledge base",
            None,
            "hub",
            "Aegis's own runbooks, fault catalog and past incidents (set up with Aegis, in .env)",
            singleton=True,
            fields=(),
        ),
        ComponentType(
            "actions",
            "Action endpoint",
            "needed",
            "hub",
            "Where approved fixes are sent; every call carries a single-use token signed by Aegis",
            need="actions",
            testable=True,
            singleton=True,
            fields=(
                _f(
                    "url",
                    "Base URL",
                    "url",
                    required=True,
                    placeholder="https://app.example.com",
                ),
                _f(
                    "auth",
                    "Authentication besides the signed token",
                    "select",
                    required=True,
                    default="Signed token only",
                    options=("Signed token only", "Signed token + API key", "Mutual TLS"),
                ),
                _f(
                    "api_key_header",
                    "API key header",
                    required=True,
                    default="X-API-Key",
                    when=("auth", "Signed token + API key"),
                ),
                _f(
                    "api_key",
                    "API key",
                    "secret",
                    required=True,
                    when=("auth", "Signed token + API key"),
                ),
                _f(
                    "client_cert",
                    "Client certificate and key (PEM)",
                    "secret",
                    required=True,
                    when=("auth", "Mutual TLS"),
                    max_length=20000,
                ),
                _f(
                    "timeout_seconds",
                    "Timeout (seconds)",
                    "number",
                    required=True,
                    default="20",
                    minimum=1,
                ),
            ),
        ),
        ComponentType(
            "grafana",
            "Grafana",
            "integration",
            "external",
            "Dashboards linked from incidents",
            testable=True,
            fields=(
                _f("url", "Base URL", "url", required=True),
                _f("token", "Service account token", "secret"),
                _f("org", "Organisation id", "number", default="1"),
            ),
        ),
        ComponentType(
            "teams",
            "Microsoft Teams",
            "integration",
            "external",
            "Alerts and approval cards in a channel",
            need="notify",
            testable=True,
            fields=(
                _f("webhook", "Incoming webhook URL", "secret", required=True),
                _f("channel", "Channel name"),
                _f(
                    "min_priority",
                    "Notify from priority",
                    "select",
                    required=True,
                    options=("Critical", "High", "Medium", "Low"),
                ),
            ),
        ),
        ComponentType(
            "email",
            "Email (SMTP)",
            "integration",
            "external",
            "Alerts by email",
            need="notify",
            testable=True,
            fields=(
                _f("host", "SMTP host", required=True),
                _f("port", "Port", "number", required=True, default="587"),
                _f(
                    "security",
                    "Security",
                    "select",
                    required=True,
                    options=("STARTTLS", "TLS", "None"),
                ),
                _f("username", "Username"),
                _f("password", "Password", "secret"),
                _f("sender", "From address", required=True),
                _f("recipients", "To addresses", "list", required=True),
                _f(
                    "min_priority",
                    "Notify from priority",
                    "select",
                    default="High",
                    options=("Critical", "High", "Medium", "Low"),
                ),
            ),
        ),
        ComponentType(
            "ticketing",
            "Ticketing",
            "integration",
            "external",
            "ServiceNow or Jira: incidents raised as tickets",
            testable=True,
            fields=(
                _f("kind", "System", "select", required=True, options=("ServiceNow", "Jira")),
                _f("url", "Base URL", "url", required=True),
                _f("user", "User or email", required=True),
                _f("token", "API token", "secret", required=True),
                _f("queue", "Assignment group or project", required=True),
            ),
        ),
        # A product can be drawn as separate Frontend, Backend and Database boxes, as one
        # Application service, or any mix (story M-07): each box is watched by what it has, its
        # log names, its rules, its probe.
        ComponentType(
            "frontend",
            "Frontend",
            "monitored",
            "system",
            "What people open in the browser; Aegis probes its address",
            testable=True,
            connect=("url",),
            fields=(
                _f(
                    "url",
                    "Address people open",
                    "url",
                    required=True,
                    placeholder="https://app.example.com",
                ),
                PROBE_SECONDS,
                LOG_NAMES,
                RULES,
                OWNER,
                OWNER_CONTACT,
            ),
        ),
        ComponentType(
            "backend",
            "Backend service",
            "monitored",
            "system",
            "An API, worker or job of the product, judged from its logs and its health URL",
            testable=True,
            connect=("health_url",),
            fields=(
                _f(
                    "components",
                    "Log component names",
                    "list",
                    required=True,
                    placeholder="my-app-api",
                ),
                RULES,
                _f("health_url", "Health URL (optional probe)", "url"),
                PROBE_SECONDS,
                OWNER,
                OWNER_CONTACT,
            ),
        ),
        ComponentType(
            "app",
            "Application service",
            "monitored",
            "system",
            "The product, or a part of it, in one box: frontend, backend and maybe its database",
            testable=True,
            connect=("health_url",),
            fields=(
                _f(
                    "covers",
                    "What it covers",
                    "select",
                    required=True,
                    default="Frontend and backend",
                    options=(
                        "Frontend and backend",
                        "Backend only",
                        "Backend and database",
                        "Frontend, backend and database",
                    ),
                ),
                LOG_NAMES,
                RULES,
                _f("health_url", "Health URL (optional probe)", "url"),
                PROBE_SECONDS,
                OWNER,
                OWNER_CONTACT,
            ),
        ),
        ComponentType(
            "database",
            "Database",
            "monitored",
            "hub",
            "A control or target database. PostgreSQL and Oracle are signed in to with the "
            "read-only user; the others are checked by their port",
            testable=True,
            connect=("host",),
            fields=(
                _f(
                    "engine",
                    "Engine",
                    "select",
                    required=True,
                    options=("Oracle", "SQL Server", "PostgreSQL", "Fabric", "MySQL"),
                ),
                RULES,
                _f("host", "Host (for read-only checks)"),
                _f("port", "Port", "number"),
                _f("database", "Service or database name"),
                _f("username", "Read-only user"),
                _f("password", "Read-only user's password", "secret"),
                PROBE_SECONDS,
                OWNER,
                OWNER_CONTACT,
            ),
        ),
        ComponentType(
            "bus",
            "Message bus (Kafka)",
            "monitored",
            "hub",
            "Events between the product's services; with a consumer group, its lag is watched",
            testable=True,
            connect=("brokers",),
            fields=(
                _f("brokers", "Brokers", "list", placeholder="kafka-1:9092, kafka-2:9092"),
                _f("consumer_group", "Consumer group to watch (lag)"),
                _f(
                    "max_lag",
                    "Most messages behind before it's a problem",
                    "number",
                    default="10000",
                    minimum=1,
                ),
                RULES,
                _f(
                    "security",
                    "Security",
                    "select",
                    required=True,
                    default="Plaintext",
                    options=KAFKA_SECURITY,
                ),
                _f("username", "SASL user", required=True, when=("security", "SASL_SSL (PLAIN)")),
                _f("password", "SASL password", "secret"),
                PROBE_SECONDS,
                OWNER,
                OWNER_CONTACT,
            ),
        ),
        ComponentType(
            "sftp",
            "File staging (SFTP)",
            "monitored",
            "system",
            "Where files wait between steps",
            testable=True,
            connect=("host",),
            fields=(
                _f("host", "Host"),
                _f("port", "Port", "number", default="22"),
                _f("path", "Path"),
                RULES,
                _f("username", "User"),
                _f("key", "Private key or password", "secret", max_length=20000),
                PROBE_SECONDS,
                OWNER,
                OWNER_CONTACT,
            ),
        ),
        ComponentType(
            "saas",
            "External system",
            "monitored",
            "external",
            "A system the product depends on, such as Oracle Fusion",
            testable=True,
            connect=("status_url",),
            fields=(
                _f("url", "Base URL", "url"),
                _f("status_url", "Status URL (optional probe)", "url"),
                RULES,
                PROBE_SECONDS,
                OWNER,
                OWNER_CONTACT,
            ),
        ),
        ComponentType(
            AEGIS,
            "Aegis",
            None,
            "hub",
            "Aegis itself: always on the map, judged by its agents' heartbeats",
            # Who an incident on no box, or on a box without an owner, goes to (story M-08).
            fields=(
                _f("default_owner", "Default owner (team or person)"),
                _f("default_owner_contact", "Default owner's contact (email or group)"),
            ),
            singleton=True,
        ),
    )
}

NEEDS: tuple[tuple[Need, str, str], ...] = (
    ("log", "A log source", "Nothing is detected in this environment."),
    ("actions", "An action endpoint", "Fixes can be proposed and approved, but not run."),
    ("notify", "Notifications (optional)", "Nobody is told outside the console."),
)


def shown(spec: FieldSpec, values: dict[str, Any]) -> bool:
    return spec.when is None or values.get(spec.when[0]) == spec.when[1]


def clean_values(
    component_type: ComponentType, raw: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """The component's non-secret values, typed, and every problem with them (empty when fine).
    A setting left out takes its type's default. Unknown keys and secrets are refused: secrets
    never travel in a component's values."""
    problems: list[str] = []
    values: dict[str, Any] = {}
    for key in raw:
        spec = component_type.spec(key)
        if spec is None:
            problems.append(f"{key}: not a setting of {component_type.name}")
        elif spec.kind == "secret":
            problems.append(f"{spec.label}: secrets are set on their own, never in the values")
    for spec in component_type.fields:
        if spec.kind == "secret":
            continue
        value = raw.get(spec.key)
        if value is None or value == "" or value == []:
            if spec.default is None:
                continue
            value = spec.default
        if spec.kind == "toggle":
            if not isinstance(value, bool):
                problems.append(f"{spec.label}: must be on or off")
                continue
            values[spec.key] = value
        elif spec.kind == "number":
            try:
                number = float(value)
            except (TypeError, ValueError):
                problems.append(f"{spec.label}: must be a number")
                continue
            if number < 0:
                problems.append(f"{spec.label}: can't be negative")
                continue
            if spec.minimum is not None and number < spec.minimum:
                problems.append(f"{spec.label}: at least {spec.minimum:g}")
                continue
            values[spec.key] = int(number) if number.is_integer() else number
        elif spec.kind == "list":
            items = value if isinstance(value, list) else str(value).split(",")
            cleaned = [str(item).strip() for item in items if str(item).strip()]
            if any(len(item) > 200 for item in cleaned) or len(cleaned) > 50:
                problems.append(f"{spec.label}: at most 50 items of 200 characters")
                continue
            values[spec.key] = cleaned
        else:
            text = str(value).strip()
            if len(text) > spec.max_length:
                problems.append(f"{spec.label}: at most {spec.max_length} characters")
                continue
            if spec.kind == "select" and text not in spec.options:
                problems.append(f"{spec.label}: one of {', '.join(spec.options)}")
                continue
            values[spec.key] = text
    return values, problems


def missing(
    component_type: ComponentType, values: dict[str, Any], secrets_set: set[str]
) -> list[str]:
    """Required settings (shown ones only) that have no value."""
    return [
        spec.label
        for spec in component_type.fields
        if spec.required
        and shown(spec, values)
        and not (
            spec.key in secrets_set
            if spec.kind == "secret"
            else values.get(spec.key) not in (None, "", [])
        )
    ]


def needs_connection_test(component_type: ComponentType, values: dict[str, Any]) -> bool:
    """Whether this component has a connection to test at all."""
    if not component_type.testable:
        return False
    return not component_type.connect or any(values.get(key) for key in component_type.connect)
