"""Public storefront collection and automatic group endpoints (`/api/v1/collections/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings, get_settings
from core.database import get_db
from schemas.collection import (
    AutomaticGroupResponse,
    PublicCollectionDetailResponse,
    PublicCollectionResponse,
)
from services import collection_service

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
