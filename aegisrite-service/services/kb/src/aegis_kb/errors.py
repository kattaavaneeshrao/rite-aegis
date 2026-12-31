"""Domain errors with stable machine-readable codes (rendered as RFC 9457 problem+json by the API)."""

from __future__ import annotations

from typing import Any


class AegisError(Exception):
    """Base class. `code` is stable and part of the API contract; `status` is the HTTP status."""

    code = "internal_error"
    status = 500
    title = "Internal error"

    def __init__(self, detail: str = "", *, extra: dict[str, Any] | None = None) -> None:
        super().__init__(detail or self.title)
        self.detail = detail or self.title
        self.extra = extra or {}


class Unauthenticated(AegisError):
    code, status, title = "unauthenticated", 401, "Authentication required"


class PolicyDenied(AegisError):
    code, status, title = "policy_denied", 403, "Not permitted"


class NotFound(AegisError):
    code, status, title = "not_found", 404, "Not found"


class Conflict(AegisError):
    code, status, title = "conflict", 409, "Conflict"


class ValidationFailed(AegisError):
    code, status, title = "validation_failed", 422, "Validation failed"


class PreconditionFailed(AegisError):
    code, status, title = "precondition_failed", 412, "The resource changed since you read it"


class PreconditionRequired(AegisError):
    code, status, title = "precondition_required", 428, "If-Match header required"


class IdempotencyReuse(AegisError):
    code, status, title = "idempotency_key_reuse", 422, "Idempotency-Key reused with a different request"


class IdempotencyKeyRequired(AegisError):
    code, status, title = "idempotency_key_required", 400, "Idempotency-Key header required"


class PayloadTooLarge(AegisError):
    code, status, title = "payload_too_large", 413, "Payload too large"


class UnsupportedFormat(ValidationFailed):
    code, title = "unsupported_format", "Unsupported document format"


class DependencyUnavailable(AegisError):
    """A backing service (embedding, reranker, vector store, database) is down or circuit-open."""

    code, status, title = "dependency_unavailable", 503, "Dependency unavailable"


class ConnectorError(AegisError):
    code, status, title = "connector_error", 502, "Knowledge source error"


class ParseError(AegisError):
    code, status, title = "parse_error", 422, "Document could not be parsed"


class QuarantineRequired(AegisError):
    """Raised inside the pipeline to divert a document to quarantine (not an API error)."""

    code, status, title = "quarantined", 422, "Document quarantined"

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ProviderError(AegisError):
    """A pluggable part (embedder, reranker, vector store ...) is unknown, missing a dependency or
    misconfigured. Raised at start-up, so a wrong setting stops the service with a message that names the
    variable to fix instead of failing on the first request."""

    code, status, title = "provider_misconfigured", 500, "Provider misconfigured"
