"""Customer account dashboard router (`/api/v1/me/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_current_customer, require_customer_csrf
from core.config import Settings, get_settings
from core.database import get_db
from schemas.common import MessageResponse
from schemas.customer import (
    AddressCreateRequest,
    AddressResponse,
    AddressUpdateRequest,
    CustomerCancelRequestPayload,
    CustomerCancelRequestResponse,
    CustomerOrderDetailResponse,
    CustomerOrderListResponse,
)
from services import customer_service
from services.auth_service import CustomerSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/me", tags=["Customer Account"])


@router.get("/addresses", response_model=list[AddressResponse])
async def list_my_addresses(
    principal: Annotated[CustomerSessionContext, Depends(get_current_customer)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[AddressResponse]:
    """List saved delivery addresses for the logged-in customer."""
    return await customer_service.list_addresses(db, user_id=principal.user.id)


@router.post(
    "/addresses",
    response_model=AddressResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_customer_csrf)],
)
async def create_my_address(
    payload: AddressCreateRequest,
    principal: Annotated[CustomerSessionContext, Depends(get_current_customer)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AddressResponse:
    """Create a saved delivery address for the logged-in customer."""
    return await customer_service.create_address(
        db,
        user_id=principal.user.id,
        payload=payload,
    )


@router.patch(
    "/addresses/{address_id}",
    response_model=AddressResponse,
    dependencies=[Depends(require_customer_csrf)],
)
async def update_my_address(
    address_id: int,
    payload: AddressUpdateRequest,
    principal: Annotated[CustomerSessionContext, Depends(get_current_customer)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AddressResponse:
    """Update a saved delivery address owned by the logged-in customer."""
    return await customer_service.update_address(
        db,
        user_id=principal.user.id,
        address_id=address_id,
        payload=payload,
    )


@router.delete(
    "/addresses/{address_id}",
    response_model=MessageResponse,
    dependencies=[Depends(require_customer_csrf)],
)
async def delete_my_address(
    address_id: int,
    principal: Annotated[CustomerSessionContext, Depends(get_current_customer)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> MessageResponse:
    """Delete a saved delivery address owned by the logged-in customer."""
    await customer_service.delete_address(
        db,
        user_id=principal.user.id,
        address_id=address_id,
    )
    return MessageResponse(message="Address deleted successfully.")


@router.get("/orders", response_model=CustomerOrderListResponse)
async def list_my_orders(
    principal: Annotated[CustomerSessionContext, Depends(get_current_customer)],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> CustomerOrderListResponse:
    """List paginated orders placed while logged into this customer account."""
    return await customer_service.list_customer_orders(
        db,
        user_id=principal.user.id,
        page=page,
        page_size=page_size,
    )


@router.get("/orders/{order_number}", response_model=CustomerOrderDetailResponse)
async def get_my_order_detail(
    order_number: str,
    principal: Annotated[CustomerSessionContext, Depends(get_current_customer)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CustomerOrderDetailResponse:
    """Return customer-safe order detail and timeline for a logged-in customer's order."""
    return await customer_service.get_customer_order_detail(
        db,
        user_id=principal.user.id,
        order_number=order_number,
    )


@router.post(
    "/orders/{order_number}/cancel-request",
    response_model=CustomerCancelRequestResponse,
    dependencies=[Depends(require_customer_csrf)],
)
async def request_my_order_cancel(
    order_number: str,
    payload: CustomerCancelRequestPayload,
    request: Request,
    principal: Annotated[CustomerSessionContext, Depends(get_current_customer)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> CustomerCancelRequestResponse:
    """Submit a cancellation request for a Pending or Confirmed order."""
    return await customer_service.request_order_cancel(
        db,
        user_id=principal.user.id,
        order_number=order_number,
        payload=payload,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
