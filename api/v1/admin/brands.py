"""Admin Brand CRUD endpoints (`/api/v1/admin/brands/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import CATALOG_MANAGE
from schemas.brand import (
    BrandCreateRequest,
    BrandListResponse,
    BrandResponse,
    BrandUpdateRequest,
)
from schemas.common import MessageResponse
from services import brand_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/brands", tags=["Admin Brands"])


@router.get("", response_model=BrandListResponse)
async def list_brands(
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query()] = None,
    is_active: Annotated[bool | None, Query()] = None,
) -> BrandListResponse:
    """List brands with server-side search, filtering, and pagination."""
    items, total = await brand_service.list_admin_brands(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        search=search,
        is_active=is_active,
    )
    return BrandListResponse(
        items=[BrandResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{brand_id}", response_model=BrandResponse)
async def get_brand(
    brand_id: int,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> BrandResponse:
    """Retrieve a single brand by ID."""
    brand = await brand_service.get_admin_brand(
        db,
        actor=principal.admin,
        brand_id=brand_id,
    )
    return BrandResponse.model_validate(brand)


@router.post(
    "",
    response_model=BrandResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_brand(
    payload: BrandCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> BrandResponse:
    """Create a new brand."""
    brand = await brand_service.create_brand(
        db,
        actor=principal.admin,
        name=payload.name,
        slug=payload.slug,
        image_url=payload.image_url,
        is_active=payload.is_active,
        sort_order=payload.sort_order,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return BrandResponse.model_validate(brand)


@router.patch("/{brand_id}", response_model=BrandResponse)
async def update_brand(
    brand_id: int,
    payload: BrandUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> BrandResponse:
    """Update a brand's name, slug, image, active flag, or sort order."""
    brand = await brand_service.update_brand(
        db,
        actor=principal.admin,
        brand_id=brand_id,
        fields_set=set(payload.model_fields_set),
        name=payload.name,
        slug=payload.slug,
        image_url=payload.image_url,
        is_active=payload.is_active,
        sort_order=payload.sort_order,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return BrandResponse.model_validate(brand)


@router.delete("/{brand_id}", response_model=MessageResponse)
async def delete_brand(
    brand_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Delete a brand."""
    await brand_service.delete_brand(
        db,
        actor=principal.admin,
        brand_id=brand_id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Brand deleted.")
