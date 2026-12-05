"""Public storefront category read endpoints (`/api/v1/categories/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from schemas.category import CategoryResponse, CategoryTreeNodeResponse
from services import category_service

router = APIRouter(prefix="/categories", tags=["Categories"])


@router.get("", response_model=list[CategoryTreeNodeResponse])
async def list_public_categories(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[CategoryTreeNodeResponse]:
    """Return the active category hierarchy for storefront navigation."""
    return await category_service.list_public_category_tree(db)


@router.get("/{slug}", response_model=CategoryResponse)
async def get_public_category(
    slug: str,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CategoryResponse:
    """Return an active category by its URL slug."""
    category = await category_service.get_public_category_by_slug(db, slug=slug)
    return CategoryResponse.model_validate(category)
