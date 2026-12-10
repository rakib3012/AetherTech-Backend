"""Public storefront product listing and search endpoints."""

from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings, get_settings
from core.database import get_db
from schemas.collection import ProductAutocompleteResponse, PublicProductListResponse
from schemas.storefront import PublicProductDetailResponse
from services import catalog_service
from services.storefront_service import get_public_product_detail

router = APIRouter(prefix="/products", tags=["Products"])


@router.get("", response_model=PublicProductListResponse)
async def list_public_products(
    request: Request,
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
    collection_slug: Annotated[str | None, Query(max_length=160)] = None,
    sort: Literal["newest", "price_asc", "price_desc", "popular"] = "newest",
) -> PublicProductListResponse:
    """Return a filtered, paginated list of active products for the storefront."""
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
        spec_fields=[
            (key[5:-1], value)
            for key, value in request.query_params.multi_items()
            if key.startswith("spec[") and key.endswith("]")
        ],
        in_stock=in_stock,
        offer=offer,
        collection_slug=collection_slug,
        sort=sort,
    )


@router.get("/search", response_model=ProductAutocompleteResponse)
async def autocomplete_public_products(
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    q: Annotated[str, Query(min_length=1, max_length=200)],
    limit: Annotated[int, Query(ge=1, le=20)] = 8,
) -> ProductAutocompleteResponse:
    """Return typo-tolerant product matches for storefront search autocomplete."""
    return await catalog_service.autocomplete_products(
        db,
        query=q,
        limit=limit,
        settings=settings,
    )


@router.get("/{slug}", response_model=PublicProductDetailResponse)
async def get_public_product(
    slug: Annotated[str, Path(min_length=1, max_length=220)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PublicProductDetailResponse:
    """Return one active storefront product with reservation-aware variant stock."""
    return await get_public_product_detail(db, slug=slug)