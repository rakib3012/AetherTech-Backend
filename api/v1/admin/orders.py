"""Admin Orders endpoints (`/api/v1/admin/orders/*`)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import (
    INVENTORY_APPROVE_RESTOCK,
    ORDER_CREATE_CUSTOM,
    ORDER_DELETE,
    ORDER_EDIT,
    ORDER_EXPORT,
    ORDER_RECORD_RETURN,
    ORDER_UPDATE_STATUS,
    ORDER_VIEW,
)
from integrations.steadfast import CourierInterface, get_courier_dependency
from schemas.common import MessageResponse
from schemas.order_admin import (
    AdminOrderCallLogCreateRequest,
    AdminOrderCallLogResponse,
    AdminOrderCustomCreateRequest,
    AdminOrderDetailResponse,
    AdminOrderDuplicateCancelRequest,
    AdminOrderDuplicateMergeRequest,
    AdminOrderEditRequest,
    AdminOrderListResponse,
    AdminOrderNoteCreateRequest,
    AdminOrderReturnCreateRequest,
    AdminOrderReturnUpdateRequest,
    AdminOrderStatus,
    AdminOrderStatusUpdateRequest,
)
from services import order_admin_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin/orders", tags=["Admin Orders"])


@router.get("", response_model=AdminOrderListResponse)
async def list_orders(
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_VIEW))],
    db: Annotated[AsyncSession, Depends(get_db)],
    status_filter: Annotated[AdminOrderStatus | None, Query(alias="status")] = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    product_id: Annotated[int | None, Query(ge=1)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> AdminOrderListResponse:
    """Return filtered, paginated orders with status tabs and product filter."""
    return await order_admin_service.list_admin_orders(
        db,
        page=page,
        page_size=page_size,
        status=status_filter,
        search=search,
        product_id=product_id,
    )


@router.get("/export")
async def export_orders(
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_EXPORT))],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    status_filter: Annotated[AdminOrderStatus | None, Query(alias="status")] = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    product_id: Annotated[int | None, Query(ge=1)] = None,
    ids: Annotated[list[int] | None, Query()] = None,
) -> Response:
    """Export filtered or selected orders as formula-safe CSV."""
    csv_body = await order_admin_service.export_orders_csv(
        db,
        actor=principal.admin,
        status=status_filter,
        search=search,
        product_id=product_id,
        ids=ids,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return Response(
        content=csv_body,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="orders-export.csv"'},
    )


@router.post(
    "/custom",
    response_model=AdminOrderDetailResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_custom_order(
    payload: AdminOrderCustomCreateRequest,
    request: Request,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(ORDER_CREATE_CUSTOM)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminOrderDetailResponse:
    """Create a staff custom order with server-computed prices and stock holds."""
    return await order_admin_service.create_custom_order(
        db,
        payload=payload,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.get("/{order_id}", response_model=AdminOrderDetailResponse)
async def get_order_detail(
    order_id: int,
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_VIEW))],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> AdminOrderDetailResponse:
    """Return order detail with items, notes, timeline, RMA and allowed transitions."""
    return await order_admin_service.get_admin_order_detail(
        db,
        order_id=order_id,
        actor=principal.admin,
    )


@router.patch("/{order_id}", response_model=AdminOrderDetailResponse)
async def update_order(
    order_id: int,
    payload: AdminOrderEditRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_EDIT))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminOrderDetailResponse:
    """Apply limited edits (Operator: address and note only)."""
    return await order_admin_service.update_order_details(
        db,
        order_id=order_id,
        payload=payload,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.delete("/{order_id}", response_model=MessageResponse)
async def delete_order(
    order_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_DELETE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> MessageResponse:
    """Soft delete an order (Super Admin only)."""
    await order_admin_service.delete_order(
        db,
        order_id=order_id,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
    return MessageResponse(message="Order deleted.")


@router.post("/{order_id}/status", response_model=AdminOrderDetailResponse)
async def update_order_status(
    order_id: int,
    payload: AdminOrderStatusUpdateRequest,
    request: Request,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(ORDER_UPDATE_STATUS)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    courier_adapter: Annotated[CourierInterface | None, Depends(get_courier_dependency)],
) -> AdminOrderDetailResponse:
    """Apply a state machine status transition with value and stock rules."""
    return await order_admin_service.update_order_status(
        db,
        order_id=order_id,
        payload=payload,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
        courier_adapter=courier_adapter,
    )


@router.post("/{order_id}/duplicate/merge", response_model=AdminOrderDetailResponse)
async def merge_duplicate_order(
    order_id: int,
    payload: AdminOrderDuplicateMergeRequest,
    request: Request,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(ORDER_UPDATE_STATUS)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminOrderDetailResponse:
    """Link a duplicate order to its original, note both timelines, and cancel it."""
    return await order_admin_service.merge_duplicate_order(
        db,
        order_id=order_id,
        payload=payload,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.post("/{order_id}/duplicate/cancel", response_model=AdminOrderDetailResponse)
async def cancel_duplicate_order(
    order_id: int,
    payload: AdminOrderDuplicateCancelRequest,
    request: Request,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(ORDER_UPDATE_STATUS)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminOrderDetailResponse:
    """Cancel a flagged duplicate order through the state machine and stock rules."""
    return await order_admin_service.cancel_duplicate_order(
        db,
        order_id=order_id,
        payload=payload,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.post("/{order_id}/notes", response_model=AdminOrderDetailResponse)
async def add_order_note(
    order_id: int,
    payload: AdminOrderNoteCreateRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_EDIT))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminOrderDetailResponse:
    """Add an internal note to an order."""
    return await order_admin_service.add_order_note(
        db,
        order_id=order_id,
        payload=payload,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.post(
    "/{order_id}/call-logs",
    response_model=AdminOrderCallLogResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_order_call_log(
    order_id: int,
    payload: AdminOrderCallLogCreateRequest,
    request: Request,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(ORDER_UPDATE_STATUS)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminOrderCallLogResponse:
    """Log a confirmation call attempt against an order."""
    return await order_admin_service.add_order_call_log(
        db,
        order_id=order_id,
        payload=payload,
        actor=principal.admin,
        ip_address=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.post(
    "/{order_id}/returns",
    response_model=AdminOrderDetailResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_order_return(
    order_id: int,
    payload: AdminOrderReturnCreateRequest,
    request: Request,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(ORDER_RECORD_RETURN)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminOrderDetailResponse:
    """Add a minimal RMA record without changing order status."""
    return await order_admin_service.create_order_return(
        db,
        order_id=order_id,
        payload=payload,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.patch("/{order_id}/returns/{return_id}", response_model=AdminOrderDetailResponse)
async def update_order_return(
    order_id: int,
    return_id: int,
    payload: AdminOrderReturnUpdateRequest,
    request: Request,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(ORDER_RECORD_RETURN)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminOrderDetailResponse:
    """Edit an RMA record without changing order status."""
    return await order_admin_service.update_order_return(
        db,
        order_id=order_id,
        return_id=return_id,
        payload=payload,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )


@router.post(
    "/{order_id}/returns/{return_id}/approve-restock",
    response_model=AdminOrderDetailResponse,
)
async def approve_return_restock(
    order_id: int,
    return_id: int,
    request: Request,
    principal: Annotated[
        AdminSessionContext,
        Depends(require_permission(INVENTORY_APPROVE_RESTOCK)),
    ],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> AdminOrderDetailResponse:
    """Approve inspection restock for a Returned order's RMA item (once)."""
    return await order_admin_service.approve_return_restock(
        db,
        order_id=order_id,
        return_id=return_id,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
