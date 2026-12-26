"""FastAPI dependencies for isolated async customer/admin auth, RBAC, and CSRF."""

from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings, get_settings
from core.constants import (
    ADMIN_AUTH_COOKIE,
    ADMIN_CSRF_COOKIE,
    ADMIN_JWT_AUDIENCE,
    CSRF_HEADER_NAME,
    CUSTOMER_AUTH_COOKIE,
    CUSTOMER_CSRF_COOKIE,
    CUSTOMER_JWT_AUDIENCE,
)
from core.database import get_db
from core.exceptions import AuthenticationError, PermissionDeniedError
from core.security import verify_csrf_token
from services import auth_service
from services.auth_service import AdminSessionContext, CustomerSessionContext


def require_customer_csrf(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    x_csrf_token: Annotated[str | None, Header(alias=CSRF_HEADER_NAME)] = None,
) -> None:
    """Verify double-submitted customer-scoped HMAC-signed CSRF token."""
    cookie_token = request.cookies.get(CUSTOMER_CSRF_COOKIE)
    header_token = x_csrf_token or request.headers.get(CSRF_HEADER_NAME)
    if not verify_csrf_token(
        cookie_token=cookie_token,
        header_token=header_token,
        secret=settings.CSRF_SECRET,
        scope=CUSTOMER_JWT_AUDIENCE,
    ):
        raise PermissionDeniedError("Invalid or missing CSRF token.", code="csrf_invalid")


def require_admin_csrf(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    x_csrf_token: Annotated[str | None, Header(alias=CSRF_HEADER_NAME)] = None,
) -> None:
    """Verify double-submitted admin-scoped HMAC-signed CSRF token."""
    cookie_token = request.cookies.get(ADMIN_CSRF_COOKIE)
    header_token = x_csrf_token or request.headers.get(CSRF_HEADER_NAME)
    if not verify_csrf_token(
        cookie_token=cookie_token,
        header_token=header_token,
        secret=settings.CSRF_SECRET,
        scope=ADMIN_JWT_AUDIENCE,
    ):
        raise PermissionDeniedError("Invalid or missing CSRF token.", code="csrf_invalid")


async def get_current_customer(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CustomerSessionContext:
    """Authenticate a customer from the customer-only HttpOnly cookie."""
    token = request.cookies.get(CUSTOMER_AUTH_COOKIE)
    if not token:
        raise AuthenticationError("Authentication required.")
    return await auth_service.authenticate_customer_session(db, token=token, settings=settings)


async def get_optional_current_customer(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CustomerSessionContext | None:
    """Return the authenticated customer if present and valid; otherwise None.

    Never reads admin cookies and never blocks guest storefront requests.
    """
    token = request.cookies.get(CUSTOMER_AUTH_COOKIE)
    if not token:
        return None
    try:
        return await auth_service.authenticate_customer_session(db, token=token, settings=settings)
    except AuthenticationError:
        return None


async def get_current_admin(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminSessionContext:
    """Authenticate an admin user from the admin-only HttpOnly cookie."""
    token = request.cookies.get(ADMIN_AUTH_COOKIE)
    if not token:
        raise AuthenticationError("Admin authentication required.")
    return await auth_service.authenticate_admin_session(db, token=token, settings=settings)


def require_permission(
    permission_key: str,
) -> Callable[[AdminSessionContext], AdminSessionContext]:
    """Build a FastAPI dependency enforcing a specific PRD Section 7 permission key."""

    def _dependency(
        principal: Annotated[AdminSessionContext, Depends(get_current_admin)],
    ) -> AdminSessionContext:
        if permission_key not in principal.permissions:
            raise PermissionDeniedError(f"Missing required permission: {permission_key}")
        return principal

    return _dependency


def require_any_permission(
    *permissions: str,
) -> Callable[[AdminSessionContext], AdminSessionContext]:
    """Build a FastAPI dependency enforcing that the admin holds any listed permission."""
    allowed = frozenset(permissions)

    def _dependency(
        principal: Annotated[AdminSessionContext, Depends(get_current_admin)],
    ) -> AdminSessionContext:
        if not (allowed & principal.permissions):
            joined = ", ".join(permissions)
            raise PermissionDeniedError(f"Missing required permission (one of: {joined})")
        return principal

    return _dependency
