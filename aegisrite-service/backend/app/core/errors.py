import logging
from collections.abc import Mapping, Sequence
from typing import Any, Generic, TypeVar

from fastapi import FastAPI, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)

T = TypeVar("T")


# "Unprocessable Content". Starlette renamed its constant and warns about the old name; the number
# is the same in every version this app supports.
HTTP_422 = 422


class ErrorDetail(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class APIResponse(BaseModel, Generic[T]):
    success: bool
    data: T | None = None
    error: ErrorDetail | None = None


class AppError(Exception):
    """Base domain exception with HTTP status code and structured error code."""

    def __init__(
        self,
        *,
        status_code: int = status.HTTP_400_BAD_REQUEST,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.headers = headers
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}


def _json_safe(errors: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Pydantic leaves the raised ValueError itself in ctx for a model validator: say it as text."""
    safe: list[dict[str, Any]] = []
    for error in errors:
        item = dict(error)
        ctx = item.get("ctx")
        if isinstance(ctx, dict):
            item["ctx"] = {k: str(v) if isinstance(v, Exception) else v for k, v in ctx.items()}
        safe.append(item)
    return safe


def register_error_handlers(app: FastAPI) -> None:
    """Register uniform exception handlers returning APIResponse format."""

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        logger.warning(
            "Application error: %s (%s)",
            exc.message,
            exc.code,
            extra={"details": exc.details, "path": request.url.path},
        )
        payload = APIResponse[None](
            success=False,
            error=ErrorDetail(
                code=exc.code,
                message=exc.message,
                details=exc.details,
            ),
        )
        return JSONResponse(
            status_code=exc.status_code,
            content=payload.model_dump(),
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        logger.warning("Validation failure on %s", request.url.path)
        payload = APIResponse[None](
            success=False,
            error=ErrorDetail(
                code="VALIDATION_ERROR",
                message="Invalid request payload or parameters",
                details={"errors": _json_safe(exc.errors())},
            ),
        )
        return JSONResponse(
            status_code=HTTP_422,
            content=payload.model_dump(),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        """A path or method matching no route, and any other bare HTTP error, in the envelope."""
        codes = {404: "not_found", 405: "method_not_allowed"}
        code = codes.get(exc.status_code, "http_error")
        message = "No such endpoint" if exc.status_code == 404 else str(exc.detail)
        payload = APIResponse[None](success=False, error=ErrorDetail(code=code, message=message))
        return JSONResponse(
            status_code=exc.status_code,
            content=payload.model_dump(),
            headers=dict(exc.headers) if exc.headers else None,
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled server exception: %s", str(exc))
        payload = APIResponse[None](
            success=False,
            error=ErrorDetail(
                code="INTERNAL_SERVER_ERROR",
                message="An unexpected server error occurred",
                details={},
            ),
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=payload.model_dump(),
        )
