"""Admin Shop Settings endpoints (`/api/v1/admin/settings`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import SETTINGS_MANAGE
from schemas.settings import AdminSettingsResponse, AdminSettingsUpdateRequest
from services import settings_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/settings", tags=["Admin Settings"])


@router.get("", response_model=AdminSettingsResponse)
async def get_admin_settings(
    principal: Annotated[AdminSessionContext, Depends(require_permission(SETTINGS_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AdminSettingsResponse:
    """Return all M1 shop settings (Super Admin only)."""
    return await settings_service.get_admin_settings(db, actor=principal.admin)


@router.patch("", response_model=AdminSettingsResponse)
async def update_admin_settings(
    payload: AdminSettingsUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(SETTINGS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminSettingsResponse:
    """Partially update M1 shop settings with audit log and cache invalidation."""
    return await settings_service.update_admin_settings(
        db,
        actor=principal.admin,
        payload=payload,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
