"""Admin authentication and RBAC/audit endpoints (`/api/v1/admin/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_current_admin, require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.constants import (
    ADMIN_AUTH_COOKIE,
    ADMIN_CSRF_COOKIE,
    ADMIN_JWT_AUDIENCE,
    LOGIN_RATE_LIMIT_MAX_ATTEMPTS,
    LOGIN_RATE_LIMIT_WINDOW_SECONDS,
)
from core.database import get_db
from core.permissions import ACCOUNT_CHANGE_OWN_PASSWORD, AUDIT_VIEW
from core.security import generate_csrf_token, rate_limiter
from schemas.admin import (
    AdminAuthResponse,
    AdminChangePasswordRequest,
    AdminLoginRequest,
    AdminUserResponse,
    AuditLogItemResponse,
    AuditLogListResponse,
)
from schemas.common import CsrfResponse, MessageResponse
from services import auth_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin", tags=["Admin Auth & Audit"])


def _set_admin_cookies(
    response: Response,
    *,
    token: str,
    csrf_token: str,
    settings: Settings,
) -> None:
    domain = settings.normalized_cookie_domain
    max_age = settings.ADMIN_SESSION_TTL_MINUTES * 60
    response.set_cookie(
        key=ADMIN_AUTH_COOKIE,
        value=token,
        max_age=max_age,
        httponly=True,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        domain=domain,
        path="/",
    )
    response.set_cookie(
        key=ADMIN_CSRF_COOKIE,
        value=csrf_token,
        max_age=max_age,
        httponly=False,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        domain=domain,
        path="/",
    )


def _clear_admin_cookies(response: Response, *, settings: Settings) -> None:
    domain = settings.normalized_cookie_domain
    response.delete_cookie(key=ADMIN_AUTH_COOKIE, domain=domain, path="/")
    response.delete_cookie(key=ADMIN_CSRF_COOKIE, domain=domain, path="/")


@router.get("/auth/csrf", response_model=CsrfResponse)
async def get_admin_csrf(
    response: Response,
    settings: Annotated[Settings, Depends(get_settings)],
) -> CsrfResponse:
    """Issue a signed admin CSRF cookie/token pair."""
    csrf_token = generate_csrf_token(settings.CSRF_SECRET, scope=ADMIN_JWT_AUDIENCE)
    response.set_cookie(
        key=ADMIN_CSRF_COOKIE,
        value=csrf_token,
        max_age=settings.ADMIN_SESSION_TTL_MINUTES * 60,
        httponly=False,
        secure=settings.COOKIE_SECURE,
        samesite="lax",
        domain=settings.normalized_cookie_domain,
        path="/",
    )
    return CsrfResponse(csrf_token=csrf_token)


@router.post(
    "/auth/login",
    response_model=AdminAuthResponse,
)
async def admin_login(
    payload: AdminLoginRequest,
    request: Request,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminAuthResponse:
    """Log in an admin/operator account with lockout and rate limiting."""
    ip = get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS)
    rate_limiter.check(
        f"admin_login:{ip}:{payload.email}",
        limit=LOGIN_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=LOGIN_RATE_LIMIT_WINDOW_SECONDS,
    )
    result = await auth_service.login_admin(
        db,
        email=payload.email,
        password=payload.password,
        settings=settings,
        ip=ip,
    )
    csrf_token = generate_csrf_token(settings.CSRF_SECRET, scope=ADMIN_JWT_AUDIENCE)
    _set_admin_cookies(response, token=result.token, csrf_token=csrf_token, settings=settings)
    return AdminAuthResponse(
        admin=AdminUserResponse(
            id=result.admin.id,
            name=result.admin.name,
            email=result.admin.email,
            role=result.admin.role,
            is_active=result.admin.is_active,
            permissions=result.permissions,
            created_at=result.admin.created_at,
        ),
        csrf_token=csrf_token,
    )


@router.post(
    "/auth/logout",
    response_model=MessageResponse,
    dependencies=[Depends(require_admin_csrf)],
)
async def admin_logout(
    request: Request,
    response: Response,
    principal: Annotated[AdminSessionContext, Depends(get_current_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Revoke the current admin session and clear admin cookies."""
    await auth_service.logout_admin(
        db,
        jti=principal.jti,
        admin_id=principal.admin.id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    _clear_admin_cookies(response, settings=settings)
    return MessageResponse(message="Logged out successfully.")


@router.post(
    "/auth/logout-all",
    response_model=MessageResponse,
    dependencies=[Depends(require_admin_csrf)],
)
async def admin_logout_all(
    request: Request,
    response: Response,
    principal: Annotated[AdminSessionContext, Depends(get_current_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Revoke all active sessions for the current admin user."""
    await auth_service.logout_all_admin(
        db,
        admin_id=principal.admin.id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    _clear_admin_cookies(response, settings=settings)
    return MessageResponse(message="All sessions revoked.")


@router.post(
    "/auth/change-password",
    response_model=MessageResponse,
    dependencies=[Depends(require_admin_csrf)],
)
async def admin_change_password(
    payload: AdminChangePasswordRequest,
    request: Request,
    response: Response,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(ACCOUNT_CHANGE_OWN_PASSWORD)),
    ],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Change own admin password (verifies current password, revokes sessions, logs audit)."""
    await auth_service.change_admin_password(
        db,
        admin=principal.admin,
        current_password=payload.current_password,
        new_password=payload.new_password,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    _clear_admin_cookies(response, settings=settings)
    return MessageResponse(message="Password changed. Please log in again.")


@router.get("/auth/me", response_model=AdminUserResponse)
async def admin_me(
    principal: Annotated[AdminSessionContext, Depends(get_current_admin)],
) -> AdminUserResponse:
    """Return the authenticated admin user and resolved permission keys."""
    return AdminUserResponse(
        id=principal.admin.id,
        name=principal.admin.name,
        email=principal.admin.email,
        role=principal.admin.role,
        is_active=principal.admin.is_active,
        permissions=sorted(principal.permissions),
        created_at=principal.admin.created_at,
    )


@router.get("/audit-logs", response_model=AuditLogListResponse)
async def get_audit_logs(
    principal: Annotated[AdminSessionContext, Depends(require_permission(AUDIT_VIEW))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    action: Annotated[str | None, Query()] = None,
    entity: Annotated[str | None, Query()] = None,
) -> AuditLogListResponse:
    """List audit log entries (Super Admin only per PRD AD-15 and Section 7)."""
    items, total = await auth_service.list_audit_logs(
        db,
        actor_role=principal.admin.role,
        page=page,
        page_size=page_size,
        action=action,
        entity=entity,
    )
    return AuditLogListResponse(
        items=[AuditLogItemResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )
