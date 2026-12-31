"""Typed errors of the Aegis clients. Messages are safe to log: they never hold model text or secrets."""

from __future__ import annotations


class LLMError(Exception):
    """Base of every failure to get a completion from Aegis.

    Args:
        code: Stable short code (`auth`, `rate_limited`, `timeout`, `unreachable`, `server`, `rejected`,
            `unavailable`, `bad_reply`).
        message: Safe description.
    """

    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message or code


class LLMAuthError(LLMError):
    """Aegis refused our token (401/403)."""

    def __init__(self, message: str = "Aegis refused the service token") -> None:
        super().__init__("auth", message)


class LLMRateLimited(LLMError):
    """HTTP 429. Not retried here: the caller decides when to try again."""

    def __init__(self, retry_after: float | None = None) -> None:
        super().__init__("rate_limited", "Aegis rate-limited the call")
        self.retry_after = retry_after


class LLMTimeout(LLMError):
    """The call did not finish in time. Not retried (the model may still be working)."""

    def __init__(self) -> None:
        super().__init__("timeout", "the gateway call timed out")


class LLMUnreachable(LLMError):
    """Network failure before any answer."""

    def __init__(self, detail: str = "") -> None:
        super().__init__("unreachable", detail or "Aegis is unreachable")


class LLMServerError(LLMError):
    """5xx after all retries."""

    def __init__(self, status: int) -> None:
        super().__init__("server", f"Aegis answered HTTP {status}")
        self.status = status


class LLMRejected(LLMError):
    """4xx other than auth and rate limit: the request itself is wrong (unknown agent, bad schema, too large)."""

    def __init__(self, status: int, code: str = "") -> None:
        super().__init__("rejected", f"Aegis answered HTTP {status} {code}".strip())
        self.status = status


class LLMUnavailable(LLMError):
    """The gateway answered but had no completion (no model linked, breaker open, invalid output, ...).

    Args:
        reason: The gateway's reason (`no_model`, `model_down`, `invalid_output`, `timeout`, ...).
        detail: Extra text from the gateway.
    """

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__("unavailable", f"{reason} {detail}".strip())
        self.reason = reason


class WorkContextError(Exception):
    """The work context could not be fetched (network, status, shape).

    Args:
        message: Safe description.
        code: Aegis's error code when it gave one (`not_found`, `not_awaiting_code_fix`, `jwks_unavailable`, ...).
        status: The HTTP status when there was an answer.
    """

    def __init__(self, message: str, code: str = "", status: int | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
