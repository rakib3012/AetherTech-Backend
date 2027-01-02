"""Public guest COD order creation endpoint."""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_optional_current_customer
from core.config import Settings, get_settings
from core.constants import (
    REGISTER_RATE_LIMIT_MAX_ATTEMPTS,
    REGISTER_RATE_LIMIT_WINDOW_SECONDS,
    TRACK_ORDER_RATE_LIMIT_MAX_ATTEMPTS,
    TRACK_ORDER_RATE_LIMIT_WINDOW_SECONDS,
)
from core.database import get_db
from core.security import rate_limiter
from integrations.fraud_provider import FraudProvider, get_fraud_provider_dependency
from integrations.meta_capi import MetaCapiInterface, get_meta_capi_dependency
from integrations.web_push import WebPushInterface, get_web_push_dependency
from schemas.order import OrderCreateRequest, OrderCreateResponse, OrderTrackingResponse
from services.auth_service import CustomerSessionContext
from services.order_service import create_public_order, track_public_order
from utils.helpers import get_client_ip

router = APIRouter(prefix="/orders", tags=["Orders"])


@router.post("", response_model=OrderCreateResponse, status_code=status.HTTP_201_CREATED)
async def create_order(
    payload: OrderCreateRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    idempotency_key: Annotated[
        str,
        Header(alias="Idempotency-Key", min_length=1, max_length=200),
    ],
    customer: Annotated[CustomerSessionContext | None, Depends(get_optional_current_customer)],
    fraud_provider: Annotated[FraudProvider, Depends(get_fraud_provider_dependency)],
    meta_capi_adapter: Annotated[MetaCapiInterface | None, Depends(get_meta_capi_dependency)],
    push_adapter: Annotated[WebPushInterface | None, Depends(get_web_push_dependency)],
) -> OrderCreateResponse:
    """Create a COD order with server-owned totals and idempotent replay."""
    client_ip = get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS)
    rate_limiter.check(
        f"checkout:{client_ip}",
        limit=REGISTER_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=REGISTER_RATE_LIMIT_WINDOW_SECONDS,
    )
    return await create_public_order(
        db,
        payload=payload,
        idempotency_key=idempotency_key,
        user_id=customer.user.id if customer is not None else None,
        ip=client_ip,
        user_agent=request.headers.get("user-agent"),
        fraud_provider=fraud_provider,
        meta_capi_adapter=meta_capi_adapter,
        push_adapter=push_adapter,
        event_source_url=request.headers.get("referer"),
    )


@router.get("/track", response_model=OrderTrackingResponse)
async def track_order(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    order_number: str = "",
    phone: str = "",
) -> OrderTrackingResponse:
    """Track a COD order by order number and phone without login."""
    client_ip = get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS)
    rate_limiter.check(
        f"order_track:{client_ip}",
        limit=TRACK_ORDER_RATE_LIMIT_MAX_ATTEMPTS,
        window_seconds=TRACK_ORDER_RATE_LIMIT_WINDOW_SECONDS,
    )
    return await track_public_order(
        db,
        order_number=order_number,
        phone=phone,
    )