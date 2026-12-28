"""Typed domain exceptions and FastAPI HTTP exception handlers."""

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse


class AppError(Exception):
    """Base application exception mapped to a clean HTTP response."""

    status_code: int = status.HTTP_400_BAD_REQUEST
    code: str = "app_error"

    def __init__(
        self,
        detail: str,
        *,
        code: str | None = None,
        field_errors: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        if code is not None:
            self.code = code
        self.field_errors = field_errors


class AuthenticationError(AppError):
    """Raised when credentials, session, or token are invalid or expired."""

    status_code = status.HTTP_401_UNAUTHORIZED
    code = "authentication_failed"


class PermissionDeniedError(AppError):
    """Raised when an actor lacks permission or fails CSRF verification."""

    status_code = status.HTTP_403_FORBIDDEN
    code = "permission_denied"


class AccountLockedError(AppError):
    """Raised when an admin account is locked due to failed login attempts."""

    status_code = status.HTTP_423_LOCKED
    code = "account_locked"


class NotFoundError(AppError):
    """Raised when a requested resource does not exist."""

    status_code = status.HTTP_404_NOT_FOUND
    code = "not_found"


class ConflictError(AppError):
    """Raised on uniqueness conflicts such as duplicate phone or email."""

    status_code = status.HTTP_409_CONFLICT
    code = "conflict"


class ValidationDomainError(AppError):
    """Raised on domain validation errors."""

    status_code = status.HTTP_422_UNPROCESSABLE_CONTENT
    code = "validation_error"


class RateLimitError(AppError):
    """Raised when too many requests hit a rate-limited endpoint."""

    status_code = status.HTTP_429_TOO_MANY_REQUESTS
    code = "rate_limit_exceeded"


class StorageError(AppError):
    """Raised when object storage is unconfigured or fails."""

    status_code = status.HTTP_502_BAD_GATEWAY
    code = "storage_error"

    def __init__(
        self,
        detail: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        field_errors: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail, code=code, field_errors=field_errors)
        if status_code is not None:
            self.status_code = status_code


class ConfigurationError(AppError):
    """Raised when a required runtime configuration value is unavailable."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    code = "configuration_unavailable"


class IntegrationError(AppError):
    """Raised when an external integration is unconfigured, times out, or fails."""

    status_code = status.HTTP_502_BAD_GATEWAY
    code = "integration_error"

    def __init__(
        self,
        detail: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        field_errors: dict[str, str] | None = None,
        provider: str | None = None,
        upstream_status: int | None = None,
    ) -> None:
        super().__init__(detail, code=code, field_errors=field_errors)
        if status_code is not None:
            self.status_code = status_code
        self.provider = provider
        self.upstream_status = upstream_status


def register_exception_handlers(app: FastAPI) -> None:
    """Register domain exception handlers without leaking internal traces."""

    @app.exception_handler(AppError)
    async def handle_app_error(_request: Request, exc: AppError) -> JSONResponse:
        payload: dict[str, object] = {"detail": exc.detail, "code": exc.code}
        if exc.field_errors:
            payload["field_errors"] = exc.field_errors
        return JSONResponse(status_code=exc.status_code, content=payload)
