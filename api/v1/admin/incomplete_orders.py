"""Admin Incomplete Orders endpoints (`/api/v1/admin/incomplete-orders/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import ORDER_VIEW, SETTINGS_MANAGE
from schemas.incomplete_order import (
    AdminIncompleteOrderCleanupResponse,
    AdminIncompleteOrderListResponse,
)
from services import incomplete_order_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/incomplete-orders", tags=["Admin Incomplete Orders"])


@router.get("", response_model=AdminIncompleteOrderListResponse)
async def list_incomplete_orders(
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_VIEW))],
    db: Annotated[AsyncSession, Depends(get_db)],
    search: Annotated[str | None, Query(max_length=100)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> AdminIncompleteOrderListResponse:
    """Return paginated unconverted incomplete checkouts for staff follow-up."""
    return await incomplete_order_service.list_admin_incomplete_orders(
        db,
        page=page,
        page_size=page_size,
        search=search,
    )


@router.post("/cleanup", response_model=AdminIncompleteOrderCleanupResponse)
async def cleanup_incomplete_orders(
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(SETTINGS_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminIncompleteOrderCleanupResponse:
    """Delete unconverted incomplete checkout rows older than the retention window."""
    return await incomplete_order_service.cleanup_expired_incomplete_orders(
        db,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
