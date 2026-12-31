"""Errors a connector raises.

The runner decides what to do from the class alone, so a connector must pick the right one:

* ``TransientError``: the source or the sink is having a bad moment. The runner backs off and retries.
* ``PermanentError``: retrying cannot help (bad configuration, rejected credentials, a bug).
  The runner stops the instance and reports why.

Every error has a ``message`` written for the person onboarding the product and an optional ``hint``
saying what to try next. Never put a secret value in either.
"""

from __future__ import annotations


class ConnectorError(Exception):
    """Base class for everything a connector or the SDK raises on purpose."""

    def __init__(self, message: str, *, hint: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.hint = hint


class TransientError(ConnectorError):
    """Worth retrying later."""


class PermanentError(ConnectorError):
    """Retrying will not help; a person has to act."""


class SourceUnavailableError(TransientError):
    """The source could not be reached, timed out or answered with a server error."""


class RateLimitedError(TransientError):
    """The source asked us to slow down."""

    def __init__(self, message: str, *, retry_after: float | None = None, hint: str | None = None) -> None:
        super().__init__(message, hint=hint)
        self.retry_after = retry_after


class SinkError(TransientError):
    """Events could not be published; the cursor must not advance."""


class ConfigError(PermanentError):
    """The instance configuration or one of its secret references is wrong."""


class AuthError(PermanentError):
    """The source rejected the credentials, or they are not allowed to do what we need."""


class NotSupportedError(PermanentError):
    """The connector does not implement this part of the interface."""


class ContractViolationError(PermanentError):
    """The connector broke an SDK rule, for example by emitting an event for another product."""
