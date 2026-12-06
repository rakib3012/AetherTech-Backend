"""Admin Collection CRUD and product-assignment endpoints (`/api/v1/admin/collections/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import CATALOG_MANAGE
from schemas.collection import (
    CollectionCreateRequest,
    CollectionDetailResponse,
    CollectionListResponse,
    CollectionProductsAssignRequest,
    CollectionResponse,
    CollectionUpdateRequest,
)
from schemas.common import MessageResponse
from services import collection_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/collections", tags=["Admin Collections"])


@router.get("", response_model=CollectionListResponse)
async def list_collections(
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query()] = None,
    is_active: Annotated[bool | None, Query()] = None,
    show_on_home: Annotated[bool | None, Query()] = None,
) -> CollectionListResponse:
    """List collections with server-side search, filtering, pagination, and product counts."""
    items, total = await collection_service.list_admin_collections(
        db,
        actor=principal.admin,
        page=page,
        page_size=page_size,
        search=search,
        is_active=is_active,
        show_on_home=show_on_home,
    )
    return CollectionListResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{collection_id}", response_model=CollectionDetailResponse)
async def get_collection(
    collection_id: int,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CollectionDetailResponse:
    """Retrieve a single collection by ID including its ordered products."""
    return await collection_service.get_admin_collection(
        db,
        actor=principal.admin,
        collection_id=collection_id,
    )


@router.post(
    "",
    response_model=CollectionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_collection(
    payload: CollectionCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CollectionResponse:
    """Create a new marketing collection."""
    return await collection_service.create_collection(
        db,
        actor=principal.admin,
        name=payload.name,
        slug=payload.slug,
        banner_url=payload.banner_url,
        description=payload.description,
        starts_at=payload.starts_at,
        ends_at=payload.ends_at,
        is_active=payload.is_active,
        show_on_home=payload.show_on_home,
        home_position=payload.home_position,
        seo=payload.seo,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.patch("/{collection_id}", response_model=CollectionResponse)
async def update_collection(
    collection_id: int,
    payload: CollectionUpdateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CollectionResponse:
    """Update collection metadata, schedule window, home display, or SEO fields."""
    return await collection_service.update_collection(
        db,
        actor=principal.admin,
        collection_id=collection_id,
        fields_set=set(payload.model_fields_set),
        name=payload.name,
        slug=payload.slug,
        banner_url=payload.banner_url,
        description=payload.description,
        starts_at=payload.starts_at,
        ends_at=payload.ends_at,
        is_active=payload.is_active,
        show_on_home=payload.show_on_home,
        home_position=payload.home_position,
        seo=payload.seo,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.delete("/{collection_id}", response_model=MessageResponse)
async def delete_collection(
    collection_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Delete a collection and its product memberships."""
    await collection_service.delete_collection(
        db,
        actor=principal.admin,
        collection_id=collection_id,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Collection deleted.")


@router.put("/{collection_id}/products", response_model=CollectionDetailResponse)
async def assign_collection_products(
    collection_id: int,
    payload: CollectionProductsAssignRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(CATALOG_MANAGE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CollectionDetailResponse:
    """Assign and order products within a collection."""
    return await collection_service.assign_collection_products(
        db,
        actor=principal.admin,
        collection_id=collection_id,
        product_ids=payload.product_ids,
        sort_by_newest=payload.sort_by_newest,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
