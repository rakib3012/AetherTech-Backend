"""Public incomplete checkout capture endpoint (`/api/v1/incomplete-orders`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import Settings, get_settings
from core.database import get_db
from schemas.incomplete_order import (
    IncompleteOrderCaptureRequest,
    IncompleteOrderCaptureResponse,
)
from services.incomplete_order_service import capture_incomplete_order
from utils.helpers import get_client_ip

router = APIRouter(prefix="/incomplete-orders", tags=["Incomplete Orders"])


@router.post(
    "",
    response_model=IncompleteOrderCaptureResponse,
    status_code=status.HTTP_200_OK,
)
async def capture_incomplete(
    payload: IncompleteOrderCaptureRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> IncompleteOrderCaptureResponse:
    """Capture or update an unfinished guest checkout draft for staff follow-up."""
    client_ip = get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS)
    return await capture_incomplete_order(
        db,
        payload=payload,
        client_ip=client_ip,
    )
