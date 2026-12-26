"""Public storefront settings endpoint (`/api/v1/settings/public`)."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from schemas.settings import PublicSettingsResponse
from services import settings_service

router = APIRouter(prefix="/settings", tags=["Settings"])


@router.get("/public", response_model=PublicSettingsResponse)
async def get_public_settings(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> PublicSettingsResponse:
    """Return safe public storefront settings (announcement bar, contact, WhatsApp, delivery)."""
    return await settings_service.get_public_settings(db)
