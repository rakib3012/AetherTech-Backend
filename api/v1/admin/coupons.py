"""Admin Coupon CRUD endpoints (`/api/v1/admin/coupons/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import COUPON_MANAGE
from schemas.common import MessageResponse
from schemas.coupon import (
    CouponCreateRequest,
    CouponListResponse,
    CouponResponse,
    CouponUpdateRequest,
)
from services import coupon_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/coupons", tags=["Admin Coupons"])


@router.get("", response_model=CouponListResponse)
async def list_coupons(
    principal: Annotated[AdminSessionContext, Depends(require_permission(COUPON_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query()] = None,
    is_active: Annotated[bool | None, Query()] = None,
) -> CouponListResponse:
    """List coupons with server-side search, filtering, and pagination."""
    items, total = await coupon_service.list_admin_coupons(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        search=search,
        is_active=is_active,
    )
    return CouponListResponse(
        items=[CouponResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{coupon_id}", response_model=CouponResponse)
async def get_coupon(
    coupon_id: int,
    principal: Annotated[AdminSessionContext, Depends(require_permission(COUPON_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CouponResponse:
    """Retrieve a single coupon by ID."""
    coupon = await coupon_service.get_admin_coupon(
        db,
        actor=principal.admin,
        coupon_id=coupon_id,
    )
    return CouponResponse.model_validate(coupon)


@router.post("", response_model=CouponResponse, status_code=status.HTTP_201_CREATED)
async def create_coupon(
    payload: CouponCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(COUPON_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CouponResponse:
    """Create a discount coupon."""
    coupon = await coupon_service.create_coupon(
        db,
        actor=principal.admin,
        name=payload.name,
        code=payload.code,
        coupon_type=payload.type,
        value=payload.value,
        max_discount=payload.max_discount,
        min_order=payload.min_order,
        usage_limit=payload.usage_limit,
        expires_at=payload.expires_at,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return CouponResponse.model_validate(coupon)


@router.patch("/{coupon_id}", response_model=CouponResponse)
async def update_coupon(
    coupon_id: int,
    payload: CouponUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(COUPON_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CouponResponse:
    """Update a discount coupon."""
    coupon = await coupon_service.update_coupon(
        db,
        actor=principal.admin,
        coupon_id=coupon_id,
        fields_set=set(payload.model_fields_set),
        name=payload.name,
        code=payload.code,
        coupon_type=payload.type,
        value=payload.value,
        max_discount=payload.max_discount,
        min_order=payload.min_order,
        usage_limit=payload.usage_limit,
        expires_at=payload.expires_at,
        is_active=payload.is_active,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return CouponResponse.model_validate(coupon)


@router.delete("/{coupon_id}", response_model=MessageResponse)
async def delete_coupon(
    coupon_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(COUPON_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Delete a coupon that has no redemptions."""
    await coupon_service.delete_coupon(
        db,
        actor=principal.admin,
        coupon_id=coupon_id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Coupon deleted.")
