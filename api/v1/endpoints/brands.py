"""Public storefront brand read endpoints (`/api/v1/brands/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from schemas.brand import BrandListResponse, BrandResponse
from services import brand_service

router = APIRouter(prefix="/brands", tags=["Brands"])


@router.get("", response_model=BrandListResponse)
async def list_public_brands(
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query()] = None,
) -> BrandListResponse:
    """Return active brands with pagination and search for the storefront."""
    items, total = await brand_service.list_public_brands(
        db,
        page=page,
        page_size=page_size,
        search=search,
    )
    return BrandListResponse(
        items=[BrandResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{slug}", response_model=BrandResponse)
async def get_public_brand(
    slug: str,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> BrandResponse:
    """Return an active brand by its URL slug."""
    brand = await brand_service.get_public_brand_by_slug(db, slug=slug)
    return BrandResponse.model_validate(brand)
