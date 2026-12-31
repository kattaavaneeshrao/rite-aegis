"""Aegis connector SDK. See README.md for how to write and run a connector."""

from aegis_connector.base import Connector
from aegis_connector.errors import (
    AuthError,
    ConfigError,
    ConnectorError,
    ContractViolationError,
    NotSupportedError,
    PermanentError,
    RateLimitedError,
    SinkError,
    SourceUnavailableError,
    TransientError,
)
from aegis_connector.events import (
    EventFactory,
    EventType,
    InstanceIdentity,
    SignalEvent,
    deterministic_ulid,
    raw_topic,
)
from aegis_connector.instance import ConnectorInstance, load_instance, validate_config, with_defaults
from aegis_connector.manifest import Capability, Endpoint, Manifest, resolve_egress
from aegis_connector.redaction import Redactor
from aegis_connector.results import (
    CheckResult,
    ConnectionTestReport,
    HealthReport,
    HealthState,
    PollResult,
    Step,
    StepOutcome,
    StepResult,
    StepStatus,
    run_steps,
)
from aegis_connector.runner import ConnectorRunner, RunnerState, RunnerStatus
from aegis_connector.secrets import SchemeSecretResolver, SecretResolver
from aegis_connector.sinks import JsonlSink, MemorySink, Sink, StdoutSink
from aegis_connector.state import CursorStore, FileCursorStore, MemoryCursorStore

__version__ = "0.1.0"

__all__ = [
    "AuthError",
    "Capability",
    "CheckResult",
    "ConfigError",
    "ConnectionTestReport",
    "Connector",
    "ConnectorError",
    "ConnectorInstance",
    "ConnectorRunner",
    "ContractViolationError",
    "CursorStore",
    "Endpoint",
    "EventFactory",
    "EventType",
    "FileCursorStore",
    "HealthReport",
    "HealthState",
    "InstanceIdentity",
    "JsonlSink",
    "Manifest",
    "MemoryCursorStore",
    "MemorySink",
    "NotSupportedError",
    "PermanentError",
    "PollResult",
    "RateLimitedError",
    "Redactor",
    "RunnerState",
    "RunnerStatus",
    "SchemeSecretResolver",
    "SecretResolver",
    "SignalEvent",
    "Sink",
    "SinkError",
    "SourceUnavailableError",
    "StdoutSink",
    "Step",
    "StepOutcome",
    "StepResult",
    "StepStatus",
    "TransientError",
    "__version__",
    "deterministic_ulid",
    "load_instance",
    "raw_topic",
    "resolve_egress",
    "run_steps",
    "validate_config",
    "with_defaults",
]
