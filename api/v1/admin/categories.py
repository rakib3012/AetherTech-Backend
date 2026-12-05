"""Admin Category CRUD endpoints (`/api/v1/admin/categories/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import CATALOG_MANAGE
from schemas.category import (
    CategoryCreateRequest,
    CategoryListResponse,
    CategoryResponse,
    CategoryUpdateRequest,
)
from schemas.common import MessageResponse
from services import category_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/categories", tags=["Admin Categories"])


@router.get("", response_model=CategoryListResponse)
async def list_categories(
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query()] = None,
    parent_id: Annotated[int | None, Query(ge=1)] = None,
    is_active: Annotated[bool | None, Query()] = None,
) -> CategoryListResponse:
    """List categories with server-side search, filtering, and pagination."""
    items, total = await category_service.list_admin_categories(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        search=search,
        parent_id=parent_id,
        is_active=is_active,
    )
    return CategoryListResponse(
        items=[CategoryResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{category_id}", response_model=CategoryResponse)
async def get_category(
    category_id: int,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CategoryResponse:
    """Retrieve a single category by ID."""
    category = await category_service.get_admin_category(
        db,
        actor=principal.admin,
        category_id=category_id,
    )
    return CategoryResponse.model_validate(category)


@router.post(
    "",
    response_model=CategoryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_category(
    payload: CategoryCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CategoryResponse:
    """Create a new category."""
    category = await category_service.create_category(
        db,
        actor=principal.admin,
        name=payload.name,
        slug=payload.slug,
        parent_id=payload.parent_id,
        image_url=payload.image_url,
        is_active=payload.is_active,
        sort_order=payload.sort_order,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return CategoryResponse.model_validate(category)


@router.patch("/{category_id}", response_model=CategoryResponse)
async def update_category(
    category_id: int,
    payload: CategoryUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CategoryResponse:
    """Update a category's name, slug, parent, image, active flag, or sort order."""
    category = await category_service.update_category(
        db,
        actor=principal.admin,
        category_id=category_id,
        fields_set=set(payload.model_fields_set),
        name=payload.name,
        slug=payload.slug,
        parent_id=payload.parent_id,
        image_url=payload.image_url,
        is_active=payload.is_active,
        sort_order=payload.sort_order,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return CategoryResponse.model_validate(category)


@router.delete("/{category_id}", response_model=MessageResponse)
async def delete_category(
    category_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Delete a leaf category (blocked if child categories exist)."""
    await category_service.delete_category(
        db,
        actor=principal.admin,
        category_id=category_id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Category deleted.")
