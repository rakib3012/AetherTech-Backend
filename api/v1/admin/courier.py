"""Admin Courier endpoints (`/api/v1/admin/orders/{id}/dispatch` and `/api/v1/admin/courier/*`)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import require_admin_csrf, require_permission
from core.config import Settings, get_settings
from core.database import get_db
from core.permissions import COURIER_RECONCILE, ORDER_DISPATCH
from integrations.steadfast import CourierInterface, get_courier_dependency
from schemas.courier import (
    ConsignmentListResponse,
    ConsignmentRead,
    ReconcileConsignmentRequest,
    ReconciledFilter,
    SyncActiveResponse,
)
from services import courier_service
from services.auth_service import AdminSessionContext
from utils.helpers import get_client_ip

router = APIRouter(prefix="/admin", tags=["Admin Courier"])


@router.post("/orders/{order_id}/dispatch", response_model=ConsignmentRead)
async def dispatch_order(
    order_id: int,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_DISPATCH))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    courier_adapter: Annotated[CourierInterface | None, Depends(get_courier_dependency)],
) -> ConsignmentRead:
    """Manually dispatch (or idempotently retry) a Confirmed order to Steadfast."""
    return await courier_service.dispatch_order_to_courier(
        db,
        order_id=order_id,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
        courier_adapter=courier_adapter,
    )


@router.get("/courier/consignments", response_model=ConsignmentListResponse)
async def list_consignments(
    _principal: Annotated[AdminSessionContext, Depends(require_permission(COURIER_RECONCILE))],
    db: Annotated[AsyncSession, Depends(get_db)],
    status_filter: Annotated[str | None, Query(alias="status", max_length=32)] = None,
    reconciled: Annotated[ReconciledFilter | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ConsignmentListResponse:
    """List paginated courier consignments with COD reconciliation totals."""
    return await courier_service.list_consignments(
        db,
        page=page,
        page_size=page_size,
        status_filter=status_filter,
        reconciled_filter=reconciled,
        search=search,
    )


@router.post(
    "/courier/consignments/{consignment_id}/sync",
    response_model=ConsignmentRead,
)
async def sync_consignment(
    consignment_id: int,
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_DISPATCH))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    courier_adapter: Annotated[CourierInterface | None, Depends(get_courier_dependency)],
) -> ConsignmentRead:
    """Poll Steadfast for a single consignment's latest delivery status."""
    return await courier_service.sync_consignment_status(
        db,
        consignment_id=consignment_id,
        actor=principal.admin,
        courier_adapter=courier_adapter,
    )


@router.post("/courier/sync-active", response_model=SyncActiveResponse)
async def sync_active_consignments(
    principal: Annotated[AdminSessionContext, Depends(require_permission(ORDER_DISPATCH))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    courier_adapter: Annotated[CourierInterface | None, Depends(get_courier_dependency)],
) -> SyncActiveResponse:
    """Poll Steadfast for all active (non-final) consignments."""
    return await courier_service.sync_active_consignments(
        db,
        actor=principal.admin,
        courier_adapter=courier_adapter,
    )


@router.post(
    "/courier/consignments/{consignment_id}/reconcile",
    response_model=ConsignmentRead,
)
async def reconcile_consignment(
    consignment_id: int,
    payload: ReconcileConsignmentRequest,
    request: Request,
    principal: Annotated[AdminSessionContext, Depends(require_permission(COURIER_RECONCILE))],
    _csrf: Annotated[None, Depends(require_admin_csrf)],
    db: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> ConsignmentRead:
    """Record collected COD amount for a consignment (audited)."""
    return await courier_service.reconcile_consignment_cod(
        db,
        consignment_id=consignment_id,
        payload=payload,
        actor=principal.admin,
        ip=get_client_ip(request, trust_proxy_headers=settings.TRUST_PROXY_HEADERS),
    )
