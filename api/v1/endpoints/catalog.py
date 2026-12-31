"""Public storefront catalog feed endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from schemas.storefront import ProductFeedResponse
from services.storefront_service import get_public_product_feed

router = APIRouter(prefix="/catalog", tags=["Catalog"])


@router.get("/feed", response_model=ProductFeedResponse)
async def get_product_feed(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> ProductFeedResponse:
    """Return active product variants with live price, offer price, and stock availability."""
    return await get_public_product_feed(db)
