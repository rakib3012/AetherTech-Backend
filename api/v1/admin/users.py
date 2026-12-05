"""Admin and Operator user management endpoints (`/api/v1/admin/users/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import USER_MANAGE_OPERATORS, USER_RESET_OPERATOR_PASSWORD
from schemas.admin import (
    AdminResetPasswordRequest,
    AdminUserCreateRequest,
    AdminUserListResponse,
    AdminUserResponse,
    AdminUserUpdateRequest,
)
from schemas.common import MessageResponse
from services import admin_user_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/users", tags=["Admin Users"])


def _to_response(record: admin_user_service.StaffUserRecord) -> AdminUserResponse:
    return AdminUserResponse(
        id=record.admin.id,
        name=record.admin.name,
        email=record.admin.email,
        role=record.admin.role,
        is_active=record.admin.is_active,
        permissions=record.permissions,
        created_at=record.admin.created_at,
    )


@router.get("", response_model=AdminUserListResponse)
async def list_staff_users(
    principal: Annotated[AdminSessionContext, Depends(require_permission(USER_MANAGE_OPERATORS))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    role: Annotated[str | None, Query()] = None,
    is_active: Annotated[bool | None, Query()] = None,
    search: Annotated[str | None, Query()] = None,
) -> AdminUserListResponse:
    """List staff accounts (Super Admin sees all; Admin sees Operators only)."""
    records, total = await admin_user_service.list_staff_users(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        role=role,
        is_active=is_active,
        search=search,
    )
    return AdminUserListResponse(
        items=[_to_response(record) for record in records],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{user_id}", response_model=AdminUserResponse)
async def get_staff_user(
    user_id: int,
    principal: Annotated[AdminSessionContext, Depends(require_permission(USER_MANAGE_OPERATORS))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AdminUserResponse:
    """Retrieve a single staff user by ID."""
    record = await admin_user_service.get_staff_user(
        db,
        actor=principal.admin,
        target_id=user_id,
    )
    return _to_response(record)


@router.post(
    "",
    response_model=AdminUserResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_staff_user(
    payload: AdminUserCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(USER_MANAGE_OPERATORS))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminUserResponse:
    """Create a staff user (Super Admin creates Admin/Operator; Admin creates Operator only)."""
    record = await admin_user_service.create_staff_user(
        db,
        actor=principal.admin,
        name=payload.name,
        email=payload.email,
        password=payload.password,
        role=payload.role,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return _to_response(record)


@router.patch(
    "/{user_id}",
    response_model=AdminUserResponse,
)
async def update_staff_user(
    user_id: int,
    payload: AdminUserUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(USER_MANAGE_OPERATORS))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminUserResponse:
    """Edit a staff user's name, role, or active status (last Super Admin protected)."""
    record = await admin_user_service.update_staff_user(
        db,
        actor=principal.admin,
        target_id=user_id,
        name=payload.name,
        role=payload.role,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return _to_response(record)


@router.delete(
    "/{user_id}",
    response_model=MessageResponse,
)
async def delete_staff_user(
    user_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(USER_MANAGE_OPERATORS))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Delete a staff account (last Super Admin and self-deletion protected)."""
    await admin_user_service.delete_staff_user(
        db,
        actor=principal.admin,
        target_id=user_id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Staff user deleted.")


@router.post(
    "/{user_id}/reset-password",
    response_model=MessageResponse,
)
async def reset_operator_password(
    user_id: int,
    payload: AdminResetPasswordRequest,
    request: Request,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(USER_RESET_OPERATOR_PASSWORD)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Reset an Operator's password (Super Admin only)."""
    await admin_user_service.reset_operator_password(
        db,
        actor=principal.admin,
        target_id=user_id,
        new_password=payload.new_password,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Operator password reset successfully.")
