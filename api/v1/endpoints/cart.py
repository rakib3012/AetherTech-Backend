"""Public cart validation endpoint."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from schemas.storefront import CartValidateRequest, CartValidateResponse
from services.storefront_service import validate_cart

router = APIRouter(prefix="/cart", tags=["Cart"])


@router.post("/validate", response_model=CartValidateResponse)
async def validate_public_cart(
    payload: CartValidateRequest,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CartValidateResponse:
    """Recompute cart prices, stock availability, and delivery from current records."""
    return await validate_cart(db, payload=payload)
