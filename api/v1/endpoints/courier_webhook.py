"""Public Steadfast webhook receiver (`/api/v1/courier/steadfast/webhook`)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings, get_settings
from core.database import get_db
from schemas.courier import SteadfastWebhookPayload, SteadfastWebhookResponse
from services import courier_service

router = APIRouter(prefix="/courier", tags=["Courier Webhooks"])


@router.post("/steadfast/webhook", response_model=SteadfastWebhookResponse)
async def steadfast_webhook(
    payload: SteadfastWebhookPayload,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
) -> SteadfastWebhookResponse:
    """Receive Bearer-authenticated Steadfast delivery status webhook updates."""
    return await courier_service.process_steadfast_webhook(
        db,
        authorization_header=authorization,
        payload=payload,
        settings=settings,
    )
