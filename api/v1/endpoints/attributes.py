"""Public storefront attribute schema read endpoints (`/api/v1/attributes/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from schemas.attribute import AttributeDefListResponse, AttributeDefResponse
from services import attribute_service

router = APIRouter(prefix="/attributes", tags=["Attributes"])


@router.get("", response_model=AttributeDefListResponse)
async def list_public_attributes(
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    category_id: Annotated[int | None, Query(ge=1)] = None,
    category_slug: Annotated[str | None, Query()] = None,
    is_filterable: Annotated[bool | None, Query()] = None,
) -> AttributeDefListResponse:
    """Return attribute definitions for active categories, filtered by category or filterability."""
    items, total = await attribute_service.list_public_attribute_defs(
        db,
        page=page,
        page_size=page_size,
        category_id=category_id,
        category_slug=category_slug,
        is_filterable=is_filterable,
    )
    return AttributeDefListResponse(
        items=[AttributeDefResponse.model_validate(item) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )
