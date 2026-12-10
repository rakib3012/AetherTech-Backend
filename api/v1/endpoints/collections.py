"""Public storefront collection and automatic group endpoints (`/api/v1/collections/*`)."""

from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings, get_settings
from core.database import get_db
from schemas.collection import (
    AutomaticGroupResponse,
    PublicCollectionDetailResponse,
    PublicCollectionResponse,
    PublicProductListResponse,
)
from services import catalog_service, collection_service

router = APIRouter(prefix="/collections", tags=["Collections"])


@router.get("", response_model=list[PublicCollectionResponse])
async def list_public_collections(
    db: Annotated[AsyncSession, Depends(get_db)],
    home_only: Annotated[bool, Query()] = False,
    limit: Annotated[int | None, Query(ge=1, le=50)] = None,
) -> list[PublicCollectionResponse]:
    """Return active, in-window collections that contain at least one active product."""
    return await collection_service.list_public_collections(
        db,
        home_only=home_only,
        limit=limit,
    )


@router.get("/groups/offers", response_model=AutomaticGroupResponse)
async def get_offers_group(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> AutomaticGroupResponse:
    """Return active products that have an offer price set."""
    return await collection_service.list_offer_group(
        db,
        settings=settings,
        page=page,
        page_size=page_size,
    )


@router.get("/groups/new-arrivals", response_model=AutomaticGroupResponse)
async def get_new_arrivals_group(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> AutomaticGroupResponse:
    """Return active products created within the configured New Arrivals window."""
    return await collection_service.list_new_arrivals_group(
        db,
        settings=settings,
        page=page,
        page_size=page_size,
    )


@router.get("/groups/best-selling", response_model=AutomaticGroupResponse)
async def get_best_selling_group(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> AutomaticGroupResponse:
    """Return active products in the Best Selling automatic group."""
    return await collection_service.list_best_selling_group(
        db,
        settings=settings,
        page=page,
        page_size=page_size,
    )


@router.get("/{slug}", response_model=PublicCollectionDetailResponse)
async def get_public_collection(
    slug: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> PublicCollectionDetailResponse:
    """Return a visible collection and its ordered active products by slug."""
    return await collection_service.get_public_collection_by_slug(
        db,
        slug=slug,
        settings=settings,
    )


@router.get("/{slug}/products", response_model=PublicProductListResponse)
async def list_public_collection_products(
    slug: str,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query(max_length=200)] = None,
    category_id: Annotated[int | None, Query(ge=1)] = None,
    brand_id: Annotated[int | None, Query(ge=1)] = None,
    price_min: Annotated[Decimal | None, Query(ge=Decimal("0"))] = None,
    price_max: Annotated[Decimal | None, Query(ge=Decimal("0"))] = None,
    spec: Annotated[list[str] | None, Query(max_length=20)] = None,
    in_stock: bool | None = None,
    offer: bool | None = None,
    sort: Literal["newest", "price_asc", "price_desc", "popular"] = "newest",
) -> PublicProductListResponse:
    """Return a filtered and paginated list of products in a visible collection."""
    return await catalog_service.list_public_products(
        db,
        settings=settings,
        page=page,
        page_size=page_size,
        search=search,
        category_id=category_id,
        brand_id=brand_id,
        price_min=price_min,
        price_max=price_max,
        specs=spec,
        in_stock=in_stock,
        offer=offer,
        collection_slug=slug,
        sort=sort,
    )
